---
title: Tortoise Hosted Platform Infrastructure Runbook
type: operations
domain: platform
doc_status: live
subjects.team: epistemic-team
aboutSubjects: tortoise-infra
aboutObjects: fly-io, falkordb, cloudflare
created: 2026-08-03
updated: 2026-10-14
---

# Tortoise Hosted Platform — Infrastructure Runbook

> **Retention/deletion windows:** the single source of truth is `docs/retention-and-deletion.md`. Do not restate a window here — link that document.

**Epic:** #7711 (legacy provisioning epic — provenance) · availability watchdog: #2850
**Last updated:** 2026-10-14

## 1. Initial Provisioning

### Prerequisites

- Fly.io account with `flyctl` authenticated
- Cloudflare account with `wrangler` authenticated (or dashboard access)
- GitHub repo access with Actions secrets permission
- `premiselabs.co` domain on Cloudflare DNS

### FalkorDB Cloud (managed database)

FalkorDB runs on FalkorDB Cloud (managed), which provides multi-tenancy and
per-user ACL credentials. ⛔ **Do not state an in-box persistence (AOF)
guarantee here — and do not restate the platform's snapshot cadence, retention
or loss window either.** The vendor's own docs conflict on AOF (the tier table
lists it as Pro/Enterprise while the API schema exposes `AOFPersistenceConfig`
(`everysec`) as available on Startup), so on our tier it is **contested, not
settled**; and a mechanism or window restated here is a second authority that
drifts from the real one. The durability authority — the mechanism, the loss
window and the strongest verification actually performed — is
**`docs/durability-posture.md`**; link it. Create the instance in the FalkorDB
Cloud console, then set the connection string:

**tortoise-y4mjjq (FastAPI) on Fly.io** — the app name is `fly.toml`'s `app`;
there is no `tortoise-api` app:

```bash
fly apps create tortoise-y4mjjq   # or use the existing app

# The two `gh-secret:` credentials are seeded in GitHub FIRST (§2): a value set
# only on Fly is reverted by the next deploy, and `deploy-hosted` fails closed
# when they are absent from GitHub Actions secrets (deploy-hosted.yml).
FASTAPI_KEY=$(openssl rand -hex 32)
gh secret set FASTAPI_INTERNAL_KEY --body "$FASTAPI_KEY"
fly secrets set FASTAPI_INTERNAL_KEY="$FASTAPI_KEY"

# ⚠️ Set ONCE here — every later rotation of this one invalidates all tenant
# API key hashes (§2).
PEPPER=$(openssl rand -hex 32)
gh secret set TORTOISE_SECRET_PEPPER --body "$PEPPER"
fly secrets set TORTOISE_SECRET_PEPPER="$PEPPER"

# Set FALKORDB_CLOUD_URI in GitHub Actions secrets (deploy workflow sets it on Fly).
# Hosted production (FLY_APP_NAME set) requires a rediss:// (TLS) URI — the
# entrypoint refuses any non-rediss:// value (including redis:// and docker://):
#   rediss://tortoise:<password>@<instance-endpoint>:53171/tortoise
fly deploy
fly certs create api.premiselabs.co
```

### Cloudflare Pages (Dashboard)

```bash
# Create project in Cloudflare dashboard: "tortoise-dashboard"
# Deploy the React/Vite SPA (source of truth):
./website/apps/dashboard/deploy.sh   # npm run build + wrangler pages deploy dist
# Custom domain: app.premiselabs.co → tortoise-dashboard.pages.dev
```

### R2 Bucket

```bash
wrangler r2 bucket create tortoise-backups
# Lifecycle: delete objects older than 28 days (set in dashboard)
```

### DNS (Cloudflare)

| Type | Name | Target |
|------|------|--------|
| CNAME | api | tortoise-y4mjjq.fly.dev |
| CNAME | app | tortoise-dashboard.pages.dev |

### Canonical API host — and why `tortoise.dev` is not ours (recorded 2026-09-19, #3474)

**The canonical hosted API base URL is `https://api.premiselabs.co`** (MCP at
`https://api.premiselabs.co/mcp/`). The client-facing surfaces that declare the API base
agree on that spelling — `.mcp.json`, `README.md`, `client/README.md`,
`docs/INGEST_CONTRACT.md`, `docs/data-safety.md`, and the availability watchdog's
`DEFAULT_PROBE_URL` (`.github/scripts/availability-watchdog.sh`). Other hostnames are
different surfaces, **not** competing client-facing API bases —
`tortoise.premiselabs.co` (landing / legal, Cloudflare Pages — its `/auth/start`
answers **404 by design**: the sign-in BFF moved off this origin in #4054),
`app.premiselabs.co` (dashboard — and the BFF/auth surface since #4054), and
`tortoise-y4mjjq.fly.dev` (the Fly app host, also
used as a server-side/internal base such as `INTERNAL_API_URL`).

⛔ **`tortoise.dev` is a third party's zone. Never point a client, a doc, or a DNS
record at `api.tortoise.dev`, and do not add a record for it.** Recorded so this is not
investigated a third time. The probes below are reproducible and were taken
2026-09-19 03:23 UTC (timings are single samples).

```bash
dig +short api.tortoise.dev          # 172.67.211.252, 104.21.53.100 + 2 IPv6 — Cloudflare anycast
echo | openssl s_client -connect api.tortoise.dev:443 -servername api.tortoise.dev
                                     # handshake COMPLETES; "Verify return code: 0 (ok)";
                                     # cert CN=tortoise.dev, SAN tortoise.dev + *.tortoise.dev
curl -sS -i https://api.tortoise.dev/health      # HTTP 522 "error code: 522" — a LOUD status
                                                 # code, not a hang; 16-byte body in ~20s
curl -sS -i https://tortoise.dev/                # HTTP 200, 0 bytes, x-turbo-charged-by: LiteSpeed
                                                 # → a third-party shared host, not Fly, not Pages
curl -sS https://api.premiselabs.co/health       # HTTP 200 (0.24s) — the canonical host, healthy
curl -sS https://tortoise-y4mjjq.fly.dev/health  # HTTP 200 (0.32s) — the Fly app itself
```

Ownership — reproducible evidence first, credential-gated evidence labelled as such:

- *(reproducible with Fly credentials)* `fly certs list -a tortoise-y4mjjq` →
  `api.premiselabs.co` only, and `fly certs check api.tortoise.dev` → *certificate not
  found*. Certificate Transparency (`crt.sh`) holds **no `api.tortoise.dev` SAN** — only
  `tortoise.dev`, `*.tortoise.dev`, `www…` names. Fly has never served this name.
- *(reproducible)* Registrar RDAP (`rdap.dynadot.com`, 2026-09-19): **Dynadot LLC**; the
  registrant is a privacy service (`Super Privacy Service LTD c/o Dynadot`), registered
  2024-05-19, expires 2027-05-19. Nothing in it identifies an owner we know.
- *(reproducible)* With this record excluded, nothing in the repo or its history has ever
  offered the name: `git grep -I 'api\.tortoise\.dev' -- ':!docs/infra-runbook.md'` →
  **0 hits**, and
  `git log -S'tortoise.dev' --all -- . ':(exclude)docs/infra-runbook.md'` → **0 commits**.
- *(operator-verified, credential-gated — not reproducible without Cloudflare access)*
  `GET /zones` on our Cloudflare account returned exactly `dmeer.app`, `eldato.com.mx`,
  `premiselabs.co`: **`tortoise.dev` is absent from our account.** Nameserver pairs are
  *not* used as evidence here — this account issues more than one pair (`everton`/`sonia`
  for `premiselabs.co`, `elisa`/`woz` for `eldato.com.mx`), so a different pair proves
  nothing on its own.

**Consequence: there is no in-repo fix and no DNS change for us to make.** #3831
reached the same conclusion — its earlier "remove the record" decision is VOID, because
the owner never owned the name. The issue's original "TLS black-hole" framing is also
**stale**: the host now fails *loudly* with a 522 in ~20 s instead of hanging.

The `api` CNAME target is the Fly app host (`tortoise-y4mjjq.fly.dev`) — the
earlier `tortoise-api.fly.dev` spelling did not resolve at all (`dig +short
tortoise-api.fly.dev` → empty) and was corrected under **#2968**/**#3046**. A
host that answers slowly instead of failing fast is the client-contract defect
tracked by **#3805** (one canonical base URL + bounded fail-fast).

### GitHub Actions

Set these secrets in repo Settings → Secrets and variables → Actions:

- `FLY_API_TOKEN` — from `flyctl auth token`
- `CLOUDFLARE_API_TOKEN` — from Cloudflare dashboard (Pages + R2 permissions)

## 2. Secrets Rotation

⛔ **Every secret declared `gh-secret:` is managed from GitHub.**
`.github/scripts/fly-managed-secrets.txt` is the declared inventory, and the
`Set all app secrets on Fly.io` step of `deploy-hosted.yml` re-stages each name
**it declares for propagation** from its GitHub Actions secret before the
`Deploy` step. So for those names **the GitHub secret is the upstream source,
and a rotation that updates only Fly is silently reverted by the next deploy** —
including a routine push to `main`. Update the GitHub secret first; the Fly
commands below then apply that same value without waiting for a deploy.

⛔ **Except a name recorded in the mitigation ledger (#11122)** —
`.github/scripts/fly-secret-mitigations.txt`, which declares secrets that are
**deliberately ABSENT**. The sync step drops those names from the payload, so the
deploy neither re-stages nor rotates them, and `flyctl secrets set` on Fly is the
only thing that changes them. That is the point (a mitigation an operator removed
must survive the next deploy) and it is also the hazard: **while an entry is in
force, a GitHub rotation of that name does NOT reach the app.** §8.1's ledger
subsection is the contract; to restore one, delete the entry.

The scope is the `gh-secret:` token, not "every declared name". The manifest's
other source tokens are deliberate, not gaps, and a rotation must **not**
"tidy" one of them into GitHub (the manifest header defines each token; §8.3 is
the ruling for the first):
`fly-only:<issue>` names are out-of-band **by recorded decision** —
`REGISTRY_STREAM_KEY` (`fly-only:#661`) must never be present in GitHub;
`fly-toml-env` names are applied from the versioned `fly.toml [env]`; and
`workflow` names have no GitHub secret *as their declared source*. Three of them
are re-staged on **every** run — `TORTOISE_GIT_SHA` from non-secret context
(`${GITHUB_SHA}`), `TORTOISE_GIT_DIRTY` from the build's own working tree
(`git status --porcelain`, #10447), and `TORTOISE_SESSION_LLM_MODEL` from its
GitHub secret when one is present, else the versioned default (§4.6) — so a
Fly-only value for any of them is reverted by the next deploy exactly like a
`gh-secret:` one.
`TORTOISE_CAPTURE_IN_FLIGHT` (#12992) is a **fourth**, and the one an operator is
most likely to have set by hand: it is staged unconditionally from its versioned
default `16` (`deploy-hosted.yml`, next to `TORTOISE_GIT_DIRTY`), so
`flyctl secrets set TORTOISE_CAPTURE_IN_FLIGHT=<n>` is overwritten by the next
deploy. **Change the number in the workflow, not on the app** — a hand-set value
is exactly the state that reds the provenance gate until it is declared, which
is how every hosted deploy that REACHED the gate was blocked from
2026-11-21T21:34Z (one run died earlier at `packaging-smoke`, so it never got
there, and two were cancelled) — the gate was still refusing at the last
measurement (2026-11-24T00:39Z).
`BACKUP_SWEEP_ENABLED` is the exception: it is staged to `true` **only when**
the whole backup/R2/DR secret set is present, and otherwise the assignment is
skipped and any Fly-side value is left as it was (the fail-closed default —
`docs/durability-posture.md`).

**One value, two homes — generate once, set GitHub first, then apply that same
value to Fly.** `$(openssl rand …)` re-rolled inside the `fly secrets set` line
would put a *second* value on Fly, which the next deploy overwrites with
GitHub's: a rotation that never actually rotated. The `NEW=` line below is that
rule, not decoration.

> ⛔ **Read the two rules above as UN-ENFORCED, with exactly one narrow exception — they are on the
> reader.** `#14948` retired the guards that graded THIS document: the **derived** Secrets Matrix
> column pins (every `gh-secret:` name whose GitHub Actions cell read `—`/`-`/`n/a`/`none` instead of
> `✅`) and the recipe scan (a `fly`/`flyctl secrets set <gh-secret>=$(…)` inline-minted value). Their
> only repair was editing this document, which is the re-pin treadmill that ruling ends. **The
> exception, stated so this is not an overclaim:** `tests/test_deploy_workflow.py` hardcodes
> `TORTOISE_RECORD_DSN` and still asserts that its row exists **and** that its GitHub Actions cell
> reads `✅` — flip THAT one cell and CI reds. Every other row, and the inline-`$(…)` recipe rule in
> full, is on you. The consequence is concrete and it is the #8614 silent-revert class: write
> `fly secrets set FASTAPI_INTERNAL_KEY=$(openssl rand -hex 32)` here and **nothing reds** — the next
> deploy silently re-stages GitHub's value over it. Check your own edit against both rules.

```bash
# Rotate FASTAPI_INTERNAL_KEY (no downtime — old key works during deploy)
NEW=$(openssl rand -hex 32)
gh secret set FASTAPI_INTERNAL_KEY --body "$NEW"   # GitHub first — the upstream
fly secrets set FASTAPI_INTERNAL_KEY="$NEW" --stage -a tortoise-y4mjjq
fly secrets deploy -a tortoise-y4mjjq

# Rotate TORTOISE_SECRET_PEPPER (⚠️ DOWNTIME — invalidates all API key hashes)
# Must re-provision all tenant API keys after rotation
NEW=$(openssl rand -hex 32)
gh secret set TORTOISE_SECRET_PEPPER --body "$NEW"
fly secrets set TORTOISE_SECRET_PEPPER="$NEW" --stage -a tortoise-y4mjjq
fly secrets deploy -a tortoise-y4mjjq
```

A bare `fly secrets set` (no `--stage`) restarts every Machine; `fly secrets set
… --stage -a tortoise-y4mjjq` followed by `fly secrets deploy -a tortoise-y4mjjq`
applies the same value without an image rebuild. Either way the GitHub secret is
the step that matters for a `gh-secret:` name (§8.4).

### Rotating the FalkorDB Cloud DB credential (`FALKORDB_CLOUD_URI`)

Needed because the URI is a credential the app holds, and the leak class is real
— it appeared in the boot log stream until #2923. The credential lives in **two**
places, and the ordering is the whole procedure:

| Home | Role |
|---|---|
| GitHub Actions secret `FALKORDB_CLOUD_URI` | the **upstream** source — declared `gh-secret:FALKORDB_CLOUD_URI` in `.github/scripts/fly-managed-secrets.txt` |
| The Fly secret of the same name | pushed from GitHub by the `Set all app secrets on Fly.io` step (`flyctl secrets set --stage … --app tortoise-y4mjjq`), applied by the `Deploy` step |

⛔ **Rotating Fly alone is void.** Any `deploy-hosted` run re-stages
`secrets.FALKORDB_CLOUD_URI` and overwrites the Fly value with the GitHub one.
**Update the GitHub secret first**, and keep the old credential alive until step 4
below is green.

1. **Create a new DB user** — a **named** per-user ACL user via
`POST https://api.falkordb.cloud/v1/customer-ldap/instances/{instanceId}/users`,
*not* a change to the instance's default `falkordb` user. Rotation is **per
user** (`PUT …/users/{username}`), so the old credential still works — zero
downtime so far.

   ⛔ **On FalkorDB Cloud the per-graph ACL user is NOT provisionable, and the
   app no longer tries.** `TORTOISE_ACL_LAYER = "off"` in `fly.toml`'s `[env]`
   (owner decision 2026-10-26, **#8617**): no database credential the app may
   hold carries `+ACL` — the vendor's presets do not grant it and `ACL` is not
   in the allowed-commands list — so every attempt was a refusal, and before
   the decision **every hosted graph mint rolled back** (dashboard *Create
   graph* 503'd on production `e1e3e80`; the decision re-checked the mechanism
   at `origin/main@fffcc7c0` — see #8617). With the layer
   declared off, `create_acl_user()` answers `absent_by_design` *before* it
   contacts the server, the graph mints, and the absence is **recorded**: one
   log line per process per absence kind, and distinct `absent_by_design` /
   `denied` / `absent` / `provisioned` counters in
   `POST /v1/internal/backups/acl-reconcile`, with `absent_reasons`
   (`no_uri` / `no_graph_module` / `layer_down`, summing to `absent`) naming
   WHICH absence the bare `absent` total would otherwise hide. (`unknown` and
   `probe_unreadable` can appear there too — treat either as a CODE DEFECT, not
   as an operator state: a path returned `absent` without classifying it.) On
   this lane the only reachable counter is `absent_by_design`, for every custom
   graph.

   **What that costs, stated plainly:** on the hosted product there is **no
   database-level second wall** between graphs. What isolates a graph there is
   our own code (a key is bound to one graph and every request is checked
   against it) plus the separate `org_{org_id}_{gid}` namespace. Do not
   describe the hosted lane as having the per-graph ACL layer — it does not.

   **So the credential in `FALKORDB_CLOUD_URI` must cover the app's DATA path —
   plus restore publication and storage measurement.** The console's **`Write`** preset
   supplies the basic data commands — `+GRAPH.QUERY +GRAPH.RO_QUERY +GRAPH.EXPLAIN
   +GRAPH.PROFILE +GRAPH.LIST +GRAPH.DELETE +GRAPH.COPY +PING`, plus the key
   verbs (`DEL` / `RESTORE` / `RENAME`) and `EXISTS` (the SDK's retry presence
   probe). It does **not** cover the per-org
   storage meter (`tortoise/graph_storage.py`, driven by the backup sweep): the
   vendor makes `GRAPH.MEMORY` **Admin-only**, so on the `Write` preset every
   org's `graph_storage_mb` reads `0.0` — permanently and silently, because a
   failed measurement records nothing and the read side maps an absent row to
   zero (`metering._zero_view`). That figure is the MB overage input (#5331,
   #4495), so a quiet zero is not harmless.

   ⛔ **Neither preset is right here.** `Write` alone zeroes the storage meter
   (above); `Admin` fixes it but hands a production data-plane credential
   `+FLUSHALL +GRAPH.CONFIG +MEMORY +MONITOR +SLOWLOG +BGREWRITEAOF` to buy the
   measurement grant. Use a **custom ACL** with the vendor's `Write` string,
   `+GRAPH.MEMORY` and the restore permissions below. The API takes a raw ACL
   string (`POST …/users`).

   **Restore permissions for hosted and self-hosted deployments.** Verify
   `+WATCH +UNWATCH +MULTI +EXEC +RENAMENX +EXISTS +PTTL` on the application
   credential, including access to the staging and rollback names. A grant
   for `RENAME` alone does not grant `RENAMENX`. Before rollout, exercise a
   replacement of an existing disposable graph on the actual service tier.
   Verify both versions and rehearse recovery as described in
   [Restore / drill](ops/registry-backup-dr.md#restore--drill). A single-key
   drill does not exercise every permission. Stop rollout if the service
   refuses a transaction or puts the keys in different cluster slots.

   It does **not** need:

   - `+ACL` — the one grant the platform refuses; requiring it is what broke
     graph creation.
   - `+MODULE|LIST` — **optional ON THIS LANE, and not worth `Admin`.** The ACL
     capability probe does not run here at all (the layer is declared off, so
     `create_acl_user` returns before any server contact), unlike the
     self-hosted lane where it is required. Two other probes DO read
     `MODULE LIST`, and a refusal degrades them *safely*, not wrongly:
     `cypher_guard`'s engine-version probe reads UNKNOWN on `NOPERM` and then
     takes the conservative `WITH *` barrier (a measured no-op on the engines
     that already bind, re-probed after a TTL), and the projection's version
     probe falls back to `INFO server` and then to "undetermined" (no version
     gate). `+MODULE|LIST` exists only in the `Admin` preset, which would hand a
     production data-plane credential `+FLUSHALL +GRAPH.CONFIG +MEMORY
     +MONITOR +SLOWLOG` — a larger blast radius than the conservative barrier.
     Leave it out of the custom ACL.

   **Self-hosted graph provisioning** (#8617 ruling 2). `TORTOISE_ACL_LAYER` unset
   (the default, `strict`) still creates the per-graph user on every graph
   mint, and *there* the **app** credential genuinely needs:

   - **the vendor's `Write` preset string, VERBATIM** (the vendor's ACL page
     prints its exact string; there is no console on a self-hosted server to
     copy from — it already carries `GRAPH.QUERY`,
     `GRAPH.RO_QUERY`, `GRAPH.LIST`, `GRAPH.DELETE`, `GRAPH.COPY`, `EXISTS`,
     `INFO` and the key verbs), **plus `+GRAPH.MEMORY`** for the storage meter
     and the restore permissions above.
     ⛔ Do **not** hand-write the set from a prose list, including the one in the
     Cloud bullet: an enumeration can silently omit a verb the app does issue
     and the omission fails LATE and QUIET — `EXISTS` is the SDK's retry
     presence probe, and a refusal there makes the retry gate refuse to retry a
     graph-abort and report the graph state as UNKNOWN (`sdk.py`, #7685/#7357).
     And do **not** read `_GRAPH_COMMANDS` as this requirement: it is the
     allowlist granted to each per-graph **tenant** user (`+GRAPH.QUERY
     +GRAPH.RO_QUERY +PING`), which is how a self-hosted app credential ends up
     unable to run `GRAPH.LIST`, `GRAPH.DELETE` or the restore path;
   - **`+ACL`** — to create and rotate per-graph users at all;
   - **`+MODULE|LIST` — REQUIRED to have the layer here.** It gates
     `_falkordb_present`, and a refusal makes `create_acl_user` return `denied`
     **before any `ACL SETUSER`** — so not one per-graph user is created for any
     graph, while every mint stays green (the probe DOES log
     `MODULE LIST refused … — the ACL credential lacks +MODULE|LIST`, so a grep
     for it is the tell). MEASURED on this head: a `NOPERM` on `MODULE LIST` leaves the
     server having seen `MODULE LIST` and nothing else (`status=denied`,
     `reason=probe_denied`). That is the silent-degradation shape this whole
     change exists to end, so it is in the list of grants the APP credential
     needs even though the MINT alone would succeed without it. Read a refusal
     from the `denied` counter plus its `MODULE LIST refused …` log line — the
     reconcile breaks down `absent` by reason, not `denied`. (Only the two
     VERSION probes degrade safely without this grant; see the Cloud bullet.)

   So the self-hosted app ACL is: the vendor's `Write` string, **plus
   `+GRAPH.MEMORY`**, **`+ACL`**, **`+MODULE|LIST`** (and `+BGSAVE` if
   `tortoise backup` runs against this credential — the CLI issues it, and a
   denial is loud and never corrupts the file backup). The *mechanism* that
   consumes these lives in `tortoise/acl_graph_users.py` (`_falkordb_present`,
   `_setuser`, `layer_mode`) — that module is where the recipe is implemented,
   not a list of grants to copy, and `_GRAPH_COMMANDS` inside it is the TENANT
   user's allowlist.
2. **Update the GitHub Actions secret `FALKORDB_CLOUD_URI` first**, to the new
user's URI. This must land before any deploy and before the old credential is
disabled, or a push to `main` re-stages the credential you are retiring.
3. **Apply and verify it** — either dispatch `deploy-hosted` (the normal
`--stage` + `Deploy` + `post-deploy-verify` path), or, without an image change:

   ```bash
   fly secrets set FALKORDB_CLOUD_URI='<new-uri>' --stage -a tortoise-y4mjjq
   fly secrets deploy -a tortoise-y4mjjq
   ```

   Then `curl -sS https://api.premiselabs.co/health` → `db.ok: true` (and
   `/health/ready` 200). The `post-deploy-verify` job runs this check as its DB
   health step on a dispatch.
4. **Retire the old credential — only after step 3 is green.** Rotate the leaked
   user's password (`PUT …/users/{username}`) or delete the user (`DEL
   …/users/{username}`). ⚠️ The instance's **default** user is managed by the
   instance, not the API: it **cannot be deleted** (the API rejects it) and its
   username cannot change — if that is the credential you are retiring, rotate
   its password only. Prefer that
   per-user path over changing the instance-level `falkordbPassword`, which
   **restarts the instance** — and with in-box persistence contested (see §1 and
   `docs/durability-posture.md`), a restart on a non-AOF tier can lose writes
   since the last snapshot. Keeping the old user alive through step 3 also leaves
   rollback as a secret revert.

**Rotate in place only if you must keep the same username** (the URI's user
component cannot change): set the GitHub secret to the new password first, rotate
the password, then immediately apply the new URI —
`fly secrets set FALKORDB_CLOUD_URI='<new-uri>' --stage -a tortoise-y4mjjq &&
fly secrets deploy -a tortoise-y4mjjq` — accepting a short window in which the
machine still holds the old password and new connections fail. There is no
fully-windowless in-place order; that is why the create-a-new-user path above is
preferable.

### 2.1 Workstation credential posture — relocate, do not rotate (#4030)

§2 rotates the **deployed** secrets, which live in GitHub Actions secrets → Fly
and stay managed there (§8.1). This subsection governs the **operator
workstation**, where a plaintext credential is the exposure #4030's inventory
is about.

**The rule.** Deploy/production credential material belongs to the GitHub +
Fly stores. The repo-root `.env` is the home for **local-run** credentials
only, must stay `0600`, and is gitignored (`.gitignore:19-20`). A local copy of
a production credential, where a local job genuinely needs one, goes to the
**macOS Keychain** (access-controlled) or an owner-only `0600` file — never to
`.env`, a shared file, or a command line that lands in shell history.

**Must-stay-local, each with the consumer that forces the exception** — a
documented exception, not a silent one:

| In `.env` | Consumer | Why it cannot move |
|---|---|---|
| `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`, `VENICE_API_KEY` | the local agent runtime + the eval/ask/longmem lanes (`tortoise/model_adapters.py`) | no remote store serves a local run; the production legs already read their own stores |
| `SUPABASE_AUTH_EXTERNAL_GOOGLE_CLIENT_ID` / `_SECRET` | the **local** Supabase CLI / GoTrue (`supabase/config.toml:364-365`) | a CI store would serve no job; the hosted project's provider is dashboard-configured |
| ⚠️ `TYPESAFE_API_KEY` — **its HOME is the 0600 store, not `.env`; prefer the store** (legacy name: `JEV_API_KEY`) | the fleet's Jev callers — `agent-infra/scripts/turn-classify.py`, `ask-owner.py`, `lane-actions.py` (via `state/lane-verdict.py`); real endpoint `api.typesafe.ai` | ⛔ **the 0600 store `~/.pi/agent/jev-config.json` is the key's HOME — none of those callers reads this `.env`, and the ONLY in-repo reader is `tortoise/s2_decision_seam.py` (#5087, the S2.2/S2.3 typed-decision seam — internal, OFF unless `TORTOISE_S2_DECISION_SEAM` is set; it resolves `$TYPESAFE_API_KEY` → `$JEV_API_KEY` → the 0600 store → the repo-root `.env`, and posts to `api.typesafe.ai`)** — the one consumer that read it before was deleted by #8175. `.env.example` declares the NAME; the fleet callers resolve `$TYPESAFE_API_KEY` → `$JEV_API_KEY` → the store, and the seam additionally reads the repo-root `.env` as its LAST source — so a value there is inert for the fleet callers but IS used by an armed seam, and once `mcp_server._load_dotenv` exports it, it outranks the store for every child. ⛔ **The deployed copy under `~/.pi/agent/scripts/` is a DERIVED artifact, not authored source:** `pi-bootstrap/setup.sh` copies `turn-classify.py`/`ask-owner.py`/`lane-actions.py` out of the agent-infra checkout, so running it from an **unmigrated** checkout silently reinstalls the lookalike caller — measured 2026-10-26 21:32, when an already-migrated trio was overwritten that way. The caller leg MERGED in agent-infra#2859 (`9205ab47a`) — a bootstrap from a checkout that predates it still reinstalls the lookalike caller, so fast-forward that checkout before running `pi-bootstrap/setup.sh` and assert EVERY caller with `grep -rn 'JEV_URL =' ~/.pi/agent/scripts/turn-classify.py ~/.pi/agent/scripts/ask-owner.py ~/.pi/agent/state/lane-verdict.py` — each carries its own constant, so one file's answer says nothing about the other two. ⛔ Until 2026-10-26 these callers billed against `jevtypesafeai.com`, a lookalike host that is NOT the vendor's API (tortoise#7864) |
| `BLOG_AGENT_KEY` | the blog publish workflow — `X-Agent-Key` against the blog CMS API (`agent-infra` `skills/seo-content-generation/workflow/05-cms-publish.md`) | **it has a consumer.** The 2026-09-18 inventory recorded it as unused; re-measuring on 2026-10-14 found the publish skill reads it from this `.env` line — **do not delete it** |

**Relocated off the workstation** (implemented 2026-09-19, recorded on #4030;
values were verified byte-identical to the plaintext before the plaintext was
deleted, and the deploy leg reads the GitHub secrets either way —
`deploy-hosted.yml:340-346`, which never reads `.env`):

```bash
security find-generic-password -a danielospina -s tortoise-stripe-secret-key -w       # live restricted key
security find-generic-password -a danielospina -s tortoise-stripe-webhook-secret -w   # webhook signing secret
security find-generic-password -a danielospina -s tortoise-stripe-price-ids -w        # price catalog JSON
```

Still access-controlled where they were, per the 2026-09-18 inventory (not
re-measured by this change): the Supabase CLI management token (write reach to
production projects — Keychain) and the CRM key (`~/.minutes/attio_api_key`,
`0600` — the #388 fix, re-measured `0600` on 2026-10-14; the bridge reads it
with nothing in its launchd environment).

**Do not rotate** — owner ruling 2026-09-18: **OVERRIDES:** the
rotate-on-uncertainty practice (NIST SP 800-57 Pt 1 Rev 5; AWS IAM; Google
Cloud all treat a key of uncertain history as compromised) — the beta must ship
and earn before we spend engineering time on credential churn. The compensating
control is **relocation + least exposure**, above. **The trigger to revisit is
the beta earning, not a date.**

**Constraints a future move must respect** (from the consumer lanes, recorded so
a move is testable rather than assumed):

- **The env-var NAME must not change.** Production sets
  `SUPABASE_SERVICE_ROLE_KEY` while some readers still accept only the legacy
  `SUPABASE_SERVICE_KEY`; a rename re-opens a silent write-path fallback
  (`#3677`, closed — the surviving single-name reader is `#3744`).
- The analytics fallback file (`~/.tortoise/analytics_fallback.jsonl`) must
  survive until the code stops needing it.
- The CRM bridge must still read the key file with nothing in its launchd
  environment, and that file must stay owner-only — its resolver refuses a
  group/other-readable file and would then stop syncing silently.

**Gotchas measured on this box.**

- `security add-generic-password … -w` fed by **piped stdin** (the argv-free
  form) **silently truncates the value at 128 characters** — a 573-char price
  catalog came back as a 128-char prefix, and that was caught only because the
  write was verified by a round-trip comparison rather than a length check. Use
  the argv form for a long value, or verify the round trip.
- `premise-labs/.env`'s protection lives only in that clone's
  `.git/info/exclude`, so a FRESH clone there has no committed protection
  (tortoise's is a committed `.gitignore` rule). Its mode is `0600`.
- A credential's HOME on the workstation is otherwise recorded nowhere but an
  untracked file: `.env` is not in git, so a regenerated `.env` loses the
  pointer to these Keychain items. Keep this table current with any move.

## 3. Rollback

```bash
# List releases
fly releases -a tortoise-y4mjjq

# Rollback to previous release
fly deploy --image $(fly releases -a tortoise-y4mjjq --json | jq -r '.[1].ImageRef') -a tortoise-y4mjjq
```

## 3.5 The record's backup, and the drill that proves it restores (#9557 / R9)

**The Postgres record is the system of record**, so its durability is Postgres's own backup.
`docs/durability-posture.md` owns the *posture*; this section is the *procedure*. The mechanism is
`tortoise/record_backup.py` and its one trigger is the `record-backup` verb — the graph sweeps
(`backup_sweep.py`, `hosted_backup.py`, `selfhost_backup.py`) copy the **graph** and are not this.

```bash
# backup only — dump -> encrypt -> upload to R2 under record-backups/.
# The DSN comes from the ENVIRONMENT. Prefer the env vars: an argument
# is readable by every local user via `ps` and lands in shell history.
#
# ⛔ THE BACKUP HAS ITS OWN DSN, AND IT IS NOT THE RECORD'S (#9801). The record
# connects as `tortoise_record_app` (NOBYPASSRLS, R6), which is right for every
# read the product makes and WRONG here: a backup must see every tenant. Point
# TORTOISE_RECORD_BACKUP_DSN at a role that bypasses RLS (the table owner /
# `postgres`, or `service_role`) and keep TORTOISE_RECORD_DSN as the app role.
# Unset, the verb falls back to TORTOISE_RECORD_DSN — and when that DSN names the
# app role, it fails closed with a sentence naming the role, not an "empty
# record" (a deployment whose record DSN already bypasses RLS keeps working
# unchanged — the fallback is checked, not refused on sight).
TORTOISE_RECORD_BACKUP_DSN=... python -m tortoise record-backup

# backup + RESTORE DRILL — restore into a scratch record and compare per-table row counts
TORTOISE_RECORD_BACKUP_DSN=... TORTOISE_RECORD_SCRATCH_DSN=... \
  python -m tortoise record-backup --reset-scratch
```

Exit codes (a scheduler's only signal):

| code | meaning |
|---|---|
| `0` | backup published — and in drill mode, the restore **verified** against the source |
| `1` | the run **could not be completed** (pg_dump/pg_restore non-zero, a transport failure). What that means depends on the **failure class**, not the mode: a failure **after** the artifact was published raises `RecordRestoreFailed` and names the artifact id — the record IS backed up and only the restore is **NOT proven**: retry, and if it keeps failing check preconditions 4-5 (the scratch target's schema and the tenancy rows its foreign keys reference): a missing parent row never clears on a retry. **Any other** exit-1 failure (a dump, encrypt or upload failure, in either mode) means **nothing was published** — the record is NOT backed up |
| `2` | could not run: no/malformed DSN, R2 unavailable, psycopg2 absent, a **pooler** DSN (the source's or the drill's **scratch** one — both are refused before anything is dumped), a **source role that cannot bypass RLS** (`TORTOISE_RECORD_BACKUP_DSN` names the app role, **or** it is unset *and* its `TORTOISE_RECORD_DSN` fallback resolves to the app role — #9801), a missing/malformed `TORTOISE_BACKUP_KEY`, a populated scratch target, an **empty** record to drill, an artifact whose **integrity, shape pin or decryption does not verify**, or a `--keep` below 1. No verdict was produced — never read as green, and never retry blindly: these are configuration faults. ⚠️ **A permanent fault found AFTER the upload (the likeliest: a stale scratch credential) still exits `2`, but the artifact is already durable** — the drill publishes before it resets and restores, so the verb names the published `backup_id` and says the record IS backed up, instead of claiming nothing was backed up |
| `3` | the drill **ran** and the restored record disagrees with its source — an incident, with the tables named |

Every configuration fault is `2`, deliberately: a pooler DSN, a missing `psycopg2` and a missing
`TORTOISE_BACKUP_KEY` are fixed by editing a config, so a scheduler reading them as `1` would retry a
permanent fault forever — minting a fresh artifact (and, on a keyless box, a fresh plaintext dump)
on every attempt. `1` is reserved for "it was attempted and did not happen — try again".

⚠️ **`1` in drill mode is not "the record has no backup".** The drill cuts and publishes the
artifact *before* it restores, so a failure after that point leaves a complete, checksummed object
in `record-backups/`: the record is backed up, the restore is unproven. The verb says which of the two
it means on stderr, and the drill's own exit-1 class (`RecordRestoreFailed`) names the published
`backup_id` — so an alert rule should read the sentence, not assume an outage.

⚠️ **`2` in drill mode is not "the record has no backup" either.** The drill uploads before it
resets and restores, so a permanent configuration fault found on the scratch side (a rotated
credential is the usual one) exits `2` with a complete artifact already in `record-backups/`. The
verb names that artifact's `backup_id` and says the record IS backed up — so, as with `1`, read the
sentence rather than inferring an outage from the code. Do **not** re-run the dump to "replace" the
artifact: fix the configuration the message names first.

⚠️ **A `0` in backup-only mode is not a durability claim.** The verb prints
`NOT PROVEN RESTORABLE` in that mode on purpose: the posture asks for *"a backup whose artifact is
proven restorable"*, and only the drill mode proves it. Run the drill on a schedule of its own.

### Preconditions (each one is a measured failure, not a preference)

1. **The DIRECT connection string, not the pooler.** A transaction-mode pooler discards session
   state between transactions; a dump through it can be silently short. The verb refuses a pooler
   host or port 6543 (exit 2) rather than producing an artifact nobody can trust.

2. **A role that BYPASSES RLS — not the record's app role (#9801).** R6 arms the record as
   `tortoise_record_app` (`NOBYPASSRLS`, not the table owner) and names the database-level
   backup/restore as one of exactly **three** purposes a bypassing role may serve. Both legs of this
   verb need it, for different reasons:
   - the **drill's** `count(*)` per table returns **0** under the `*_app_tenant` policies, because
     this connection never sets `app.current_org_id` and the R6 migration chose *silent reads* (a
     missing GUC returns NULL, so rows vanish instead of raising). Pre-#9801 that surfaced as
     *"the record is EMPTY"* — a misdiagnosis that sends an operator to the data while the fault is
     the role;
   - `pg_dump`'s `row_security = off` default is an **error**, not a filtered read, for a
     `NOBYPASSRLS` role, so backup-only mode produced no artifact at all.

   The verb therefore resolves its DSN from `TORTOISE_RECORD_BACKUP_DSN` (falling back to
   `TORTOISE_RECORD_DSN` only when that variable is unset) and refuses a connection whose role does
   not bypass RLS, naming the role and this variable (exit 2 — a config edit, so retrying cannot
   clear it). A *set but blank* `TORTOISE_RECORD_BACKUP_DSN` is refused rather than fallen back:
   that is the shape a cron line takes when its environment is gone, and falling back would run the
   backup as the app role.

3. **R2 + `TORTOISE_BACKUP_KEY`**, the same credentials the graph sweep uses — one bucket, one key,
   so a deployment that backs up graphs needs nothing new.
4. **The drill's scratch target carries the record's schema** (apply `supabase/migrations`). The
   artifact is **data-only** on purpose: the schema's one home is the migrations, and a
   schema-carrying artifact cannot restore into a migrated target at all (`pg_restore` refuses
   `relation "node_identity" already exists` — measured 2026-10-22).
5. **The scratch target carries the tenancy rows the record's foreign keys reference** —
   `organizations(id)`, and `graphs(org_id, id)`. These are the control plane, not the record. A
   target without them is refused by the FK, which is the correct direction: a record dangling from
   missing tenancy is not a record. (Do **not** work around it with
   `session_replication_role = replica`.)
6. **The scratch target's record tables are EMPTY.** A restore into a populated record is refused —
   it is not a drill, and `pg_restore` would either fail halfway on a duplicate key or overwrite
   live data. A successful drill **leaves them populated**, so a *scheduled* drill needs
   `--reset-scratch` (below); without it the first run succeeds and every later run is refused as
   "the target record is NOT empty".

### `--reset-scratch` — what makes a scheduled drill repeatable

With `--reset-scratch`, the verb `TRUNCATE`s the record's **own ten tables** on the scratch DSN
only, in one statement, **after the artifact has been downloaded and verified** (integrity, table
set, column pin, decryption) and before `pg_restore`. It is
opt-in because an automatic truncate would destroy the leftover state of a RED drill — the evidence
an operator needs — with nothing to show for it; for the same reason every step that can refuse on
the **artifact** (integrity, manifest shape, table set, column pin, decryption) runs before it, so a
drill refused for a bad artifact leaves the last run's evidence in place. The **target** side is not
covered by that guarantee: `restore_record_backup` re-counts the scratch and writes the payload file
before `pg_restore` runs, and a failure there happens after the truncate — a narrow residual
(one successful connect wide), named here rather than promised away. It
can never touch the record itself: a scratch DSN equal to the source is refused first, and no
`CASCADE` is used, so the tenancy rows the FKs need (`organizations`, `graphs`) are left alone.

### What the comparison tolerates, and why

The record is a **live** system of record, and it is not append-only: it takes rows in and it ages
them out (`record_projection` emits `DELETE` for `delete`/`merge` journal ops, and the erasure RPC
removes all ten tables). The artifact is cut from a snapshot taken after the manifest's row counts,
so rows committed in that gap are legitimately in the artifact and not in the count. The drill
therefore compares each table against the window `[min(before, after), max(before, cut, after)]`,
where `before` is the pre-dump count, `cut` is a count taken immediately **before `pg_dump` starts**,
and `after` is a re-count taken once the dump has finished: below the floor is **loss** (rows that
existed before the dump did not come back), above the ceiling is a restore carrying rows no source
read ever observed (duplication or a corrupt artifact). The ceiling is the **largest read the drill
takes OUTSIDE the dump**, not one endpoint: rows can land after `before` and age out before `after`,
so a healthy artifact may legitimately carry more than either endpoint shows — an endpoint ceiling
refused that artifact with a sentence the run had already disproved by measuring the higher number.
Comparing exactly against a pre-dump count — the earlier behaviour — red a perfectly healthy backup
on any record with continuous writes, and a drill that reds every day on a healthy backup removes
the one falsifier this exists for. The report names a table that moved with both bounds, e.g.
`journal_event: source=512 restored=512 (source moved to 515 by the end of the dump)`.

⚠️ **`cut` is not the artifact's snapshot count, and no arithmetic over these three reads is.** The
artifact's snapshot instant falls *inside* the dump, between the `cut` read and the `after` read, so a
row inserted in that gap and deleted before `after` is in the artifact and in none of the three reads:
it lands above the ceiling and reds a healthy artifact with exit `3`. That is the one residual this
bound cannot see; closing it needs the count read from the same snapshot `pg_dump` reads
(`pg_export_snapshot` + `pg_dump --snapshot`), which is tracked in **#9795**, not implemented. So on a
live record, read the table lines in the report before treating a single exit-3 run as an outage.

The artifact's OWN `row_counts` are **never a baseline and never a bound**: the number is measured
just before the dump, so it is the drill's own reading of the source, not an independent claim.
Comparing it against a ceiling built from the same reading was a check that could never fire — the
runbook used to list a refusal no run could produce — so it is gone. What decides the verdict is the
comparison of the **restored** counts against the source reads; a manifest that inflates its own
number neither refuses a healthy run nor rescues a short restore (the drill reds with the table
named). Comparing the claim against the pre-dump count was a false incident on every live record
(#9601 review cycle 2).

### Retention

A successful run prunes `record-backups/` to the newest **14** artifacts (`--keep`). The prune only
removes objects whose manifest it could read and whose `format` it recognises; anything it cannot
attribute is left alone, because a prune that guesses deletes the only copy of something it did not
understand. It deletes under the **path the manifest was read at**, never under the `backup_id` the
file declares about itself — a hand-edited or duplicated id would otherwise redirect the deletion
onto the artifact the policy had just decided to keep. The prune runs **after** the artifact is durable and is best-effort: a failed listing or
delete logs a warning and the run still exits `0` (the backup happened) — a prune failure must never
be reported as "the record is NOT backed up". It runs on exit `0` only, so a persistently red drill
also stops retention; `--reset-scratch` is what keeps the scheduled drill on the `0` path.

⚠️ **The exit-`2` case is the one to watch, because it is the likeliest.** A drill publishes its
artifact *before* it resets and restores, so any post-publish refusal — the commonest being a **populated scratch
target because `--reset-scratch` was dropped from the cron line** — mints a new artifact and then
returns without pruning. That grows `record-backups/` by one full encrypted dump per run, without
bound, while the exit table reads as "no verdict" rather than as "retention has stopped". If the drill
has been `2` for more than `--keep` runs, count what is there with the bucket tool you already have
(`aws s3 ls --endpoint-url "https://$R2_ACCOUNT_ID.r2.cloudflarestorage.com" --region auto
"s3://$R2_BUCKET/record-backups/"` — the endpoint is DERIVED from `R2_ACCOUNT_ID`, so without it
the CLI addresses AWS and answers with an auth error that reads as "the bucket is empty"); the
reset is the repair, and it returns the job to the pruning path.

### Schedule — NOT YET DEPLOYED, and that is the current loss window

The verb is the caller; no cron currently invokes it, so **the record has no automatic archive yet**
and its loss window is whatever an operator's manual run makes it (i.e. unbounded). The line to add
is one job, alongside the graph sweep's `registry-backup-cron.yml`:

```cron
17 3 * * *   python -m tortoise record-backup --reset-scratch
```

All three DSNs are read from the environment, so the job's command line carries no password — and the
BACKUP one is **`TORTOISE_RECORD_BACKUP_DSN`**, not the app-role `TORTOISE_RECORD_DSN` (#9801): a
backup must see every tenant, and the record's own app role (`NOBYPASSRLS`) is refused with exit `2`
by design. A job armed with only `TORTOISE_RECORD_DSN` **whose record role is the app role
therefore exits `2` on every run and publishes nothing** — loud, but never a working archive. (A
record DSN that already bypasses RLS is still accepted through the fallback; the gate checks the
ROLE, not which variable supplied it.) The three are:

| variable | what it is |
|---|---|
| `TORTOISE_RECORD_BACKUP_DSN` | the **backup** connection: the DIRECT string, as a role that **bypasses RLS** (the table owner / `postgres`, or `service_role`). **This is the one the job needs.** |
| `TORTOISE_RECORD_SCRATCH_DSN` | the drill's empty scratch target (direct, not the pooler) |
| `TORTOISE_RECORD_DSN` | the record's own app-role DSN. Used only as a FALLBACK when the backup DSN is unset — and when it names the app role the run fails closed with a refusal naming the role, rather than backing up as the app role (a record DSN that already bypasses RLS is accepted: the gate checks the ROLE, not the variable) |

Once that job exists the loss window is its cadence (one day, for a daily line); until it does, do not
restate the record's loss window as anything smaller. The drill's own cadence can be slower than the
backup's — a weekly drill is enough to keep the artifact proven.

### Measured drill (2026-10-22) — what actually ran

Executed end to end against a real `postgres:17`, a **real** `pg_dump`/`pg_restore`, the real
`supabase/migrations` schema, and the real encrypt/upload/download/decrypt path (in-memory storage):

```text
verdict: RESTORED            row_total: 56
node_identity 8/8   journal_event 40/40   source 1/1   event 1/1   session 1/1
object 1/1   subject 1/1   point 1/1   relation 2/2
```

Falsifiers observed **red** in the same session (a green drill that cannot red proves nothing):

| falsifier | observed |
|---|---|
| `journal_event` forced short | `the restored record does not match its source: journal_event (source 40 → restored 0)` |
| one byte flipped in the stored artifact | `artifact integrity check failed (sha256 mismatch)` — **before** `pg_restore` ran |
| restore target already populated | `the target record is NOT empty (event=1, journal_event=40, …)` |
| drill over an EMPTY record | `the record is EMPTY — every count would match an empty scratch database` (exit `2`, no verdict: nothing ran) |
| a schema-carrying dump restored into a migrated target | `pg_restore: error: … relation "node_identity" already exists` — the measured reason the artifact is data-only |
| a target without the tenancy parents | `violates foreign key constraint "node_identity_org_id_fkey"` — the fail-closed direction |

⚠️ **Not yet run against the hosted Supabase record.** That drill needs a scratch Supabase project
and the project's direct DSN; it is the remaining operational step, and until it is done this row's
claim is *"the artifact restores into Postgres, verified per table"*, not *"the hosted record has
been restored"*.

## 4. Health Check

```bash
# API health
curl https://api.premiselabs.co/health
# → {"status": "ok"}

# Verify FalkorDB connectivity
fly ssh console -a tortoise-y4mjjq -C "python -c 'from tortoise.sdk import TortoiseSDK; sdk = TortoiseSDK(namespace=\"registry\"); print(sdk.db.ping())'"
```

### 4.1 What a client must observe on `/health` — the effect and its budget (#3811)

`/health` is the liveness surface. A client that starts against the hosted
service must observe, **within the client's own startup budget**:

| observed | value |
|---|---|
| HTTP status | **200** on the healthy path, with the body below. A dead *downstream* is `status: degraded` in the body — never a handler-generated non-200 (health truth lives in the body, not in a 5xx). **Limit, stated:** `/health` is *not* exempt from the outermost `WaitBoundMiddleware` (`_TRANSPORT_WAIT_BOUND_EXEMPT` covers only `POST /v1/context`; `/v1/internal/` is exempt separately, by the `_TRANSPORT_WAIT_BOUND_EXEMPT_PREFIX` added in #4939), so a request that does not complete inside its **10 s** wait bound (`tortoise/mcp_auth.py::_TRANSPORT_WAIT_BOUND_S`) is answered **504 + `Retry-After`** instead of hanging (#4412). That refusal is legible, but a no-retry client cannot act on it — 200-inside-the-budget is the requirement; the refusal is the legible-failure floor, not a substitute. |
| body | a JSON object carrying `status` (`"ok"` \| `"degraded"`) and `db` (`{"ok": bool, "latency_ms": …, "error": …}`). The deploy gate reads `db.ok` **by value**, never by spelling (#4470). |
| latency | **< 15 s** — the client's own eager-startup deadline. In practice **< 10 s**, because the app's own wait bound refuses first. |

**The budget's source is the client, not this document.** Pi's `mcp-client`
connects **eagerly at session start**: one attempt per eager server, a hard
15 000 ms per-server budget and **no retry** (`DEFAULT_CONNECTION_TIMEOUT_MS =
15000`, `~/.pi/agent/extensions/mcp-client/index.ts`; §6.11). 15 s is the
wall-clock envelope in which the service must be answerable for a client to
start at all — there is no second attempt. `/health` is the surface whose stall
is the **same held event loop** that fails that connect (#2924: “/health hangs
>8 s” means the loop was held, and the client's first request times out inside
the same window).

**Stated plainly:** the client's eager request targets `/mcp`, not `/health`.
`/health` reports whether the process is answerable at all, so a `/health`
response past the client's single attempt is by construction a client-visible
startup failure.

**Executed, not asserted against source text.**
`tests/test_health_client_effect.py` starts the real app on a real port, issues
the real request, and asserts the resolved status/body/latency — and re-runs it
with the data-plane probe wedged past the budget, so a handler that inherits the
stall (the #2924 shape) reds. It complements
`tests/test_health_ready_nonblocking.py`, which pins nonblocking *structure*
in-process and names no client-visible budget.

### 4.1.1 The read path's own signal — `wait_bound_breaches` (#10602)

**Symptom this exists for.** `status: "ok"` and `db.ok: true` while the core
read path fails. Measured on 2026-11-02T15:44Z: `tortoise_health` answered `ok`
with `db.latency_ms` 3,030 – 6,080 ms while **6/6** single-agent
`tortoise_search` calls were refused

```text
HTTP 504  {"error":{"code":-32009,"message":"The server's wait budget for this
           request was exceeded before a response was ready. …",
           "data":{"retry_after":10}}}
```

`status` is **not** the field that reports this, and that is a recorded decision
rather than an oversight: `degraded` is tied to an observed *failure*, never to a
latency reading, so a slow-but-reachable store must not flip it. Do not "fix" the
miss by deriving `status` from latency — that reverses the decision.

⚠️ What `degraded` folds differs by surface, and reading this section as if it
did not is how an operator debugs the wrong thing:

- on the MCP health report (`monitoring.metrics`) it is the data-plane probe
alone;
- on the hosted `/health` body this section's `curl` reads, `status` is `ok`
only when `db.ok` **and** `backup_watcher.ok` **and** `record.ok` are all true
(`tortoise/hosted_api.py`'s `health()`; the `record` counters' own section states
the `record.ok` leg, and §4.1 states which fields the body carries — it
deliberately does not restate the `status` rule, so this is the place it is
written down). So `degraded` with
`db.ok: true` there means the backup watcher or the `record` leg — not the probe.

The `wait_bound_breaches` counter below feeds **neither**: it is additive, and it
never rewrites `status` on either surface.

**Read this field instead.** The health body carries

```json
"wait_bound_breaches": {"total": 0, "by_surface": {"mcp": 0, "rest": 0}, "error": null}
```

cumulative since process start, incremented on every wait-bound refusal — the
`-32009` JSON-RPC body on the MCP surface, the `{"detail"}` 504 on the REST one.
On a **successful** read both surface keys are present, at `0`, so a measured
zero is distinguishable from a build that cannot see breaches at all.

`error` is `null` when the read succeeded and names the reason when it did not.
A failed read is **not** zeroed: `total` and `by_surface` are both `null` in that
case, because a failed read reported as `0` would be the same false reassurance
as an absent key — the None-not-zero rule this same body already applies to its
`record` counters (#9548 review P2). **Check `error` before trusting a `0`:** a
`total`-keyed alert rule sees `null` (not `0`) while the family is unreadable.

```bash
# CUMULATIVE since this process started — not a rate, not a current state.
curl -sS https://api.premiselabs.co/health | jq '.wait_bound_breaches'
```

Three properties of this number, because a counter misread as a gauge is its own
false reassurance:

- **Cumulative, not a rate.** A non-zero `total` means "breached since boot", not
  "breaching now". It resets to `0` on every deploy. Sample twice to get a rate.
- **Per process and per machine.** Every Fly machine keeps its own; a `0` from
  one `curl` is not a fleet-wide `0`. Read **each machine** over SSH against the
  app's own port — there is **no `/metrics` route on the hosted app** (§6.9
  item 2 below says the same thing about the 9090 listener: `/healthz` only,
  404 for everything else, and `serve_health` is not a `fly.toml` process):

  ```bash
  fly ssh console -a tortoise-y4mjjq -C "curl -s localhost:8000/health" | jq .wait_bound_breaches
  ```

  `jq` runs on YOUR side of the quote on purpose — the hosted image carries
  `curl` but no `jq` (§6.0's rule: probe with what the image has, parse on the
  operator's side; §6.9 item 2 is the same trap for `ss`).
- **Attributed by SURFACE, not by arm.** `mcp` covers everything under `/mcp`,
  including the pre-SSE stall the transport refuses with the JSON-RPC `-32009`
  body — which is the shape `#10602` recorded. So a recurrence of *this* P0
  shows up as `mcp`, never as `rest`.

The same field is on the MCP health tool
(`tortoise_graph_overview(section="health")`) — the surface `#10602` itself was
measured on — and in `monitoring.serve_health`'s **`/health`** body.

⛔ Do not go looking for this JSON shape on `serve_health`'s **`/metrics`**: that
endpoint is the Prometheus exposition (`generate_latest`), not the health report.
It carries the family `tortoise_wait_bound_breaches_total{surface="mcp"|"rest"}`,
with both children declared at import so a scrape never reads "absent" — but it
has **no** `total`, `by_surface` or `error` member, so the "check `error` before
trusting a `0`" rule above has no carrier there, and a failed in-process read is
not expressible on that surface. Read `/health` for the abstention; read
`/metrics` for the scrape **series** — `rate()` across two scrapes gives the
rate, but ONE sample is still a since-boot total, the same misread the bullet
above forbids for this field.

**What its absence used to cost.** Breaches were emitted to exactly one place —
a best-effort external analytics write, swallowed at `debug` on failure — so
finding this P0 required an agent to hand-measure six sequential calls. A
non-zero `total` with a healthy `db.ok` means the store is too slow for the
bound, not unreachable: the refusal is legible, the work may still complete, and
the fix is capacity or a narrower query, never a retry loop.

### 4.1.1a The pair that moves when this one goes flat — `health_setup_clamped` (#10749)

**Read both fields together.** `#10749` stopped `tortoise_health` from being *refused* by the
transport bound: its cold-start allowance is clamped under the deadline it is served under, the
`quota` block is handed what is left of that deadline at **its own** phase, and the `graph_size`
count is bounded by what the probe's ceiling leaves — so a slow probe returns `status: "unknown"`
**inside** the bound instead of a `-32009` refusal. That is the right behaviour and it makes the
counter above go **flat by design** — a clamped probe does not breach the bound. ⛔ **The one
qualifier, stated because it is real:** the arithmetic still RESERVES `PROBE_TIMEOUT` (1.5 s) for the
probe even at a 0.0 allowance, and that reservation only makes the tail **tighter** — it can never
widen it. ⛔ **The figure is a PLANNING bound, not a measured spend, and it only holds AT OR ABOVE the
reserve:** with `allowance + PROBE_TIMEOUT + GRAPH_SIZE_TIMEOUT + QUOTA_STATE_TIMEOUT <= remaining −
the 0.5 s margin` (9.50 s at a 10.00 s bound and 6.00 s at 6.50 s — the two points
`test_the_planned_phases_fit_the_bound_when_the_reserve_fits` iterates). Below 6.5 s the RESERVE's
four terms (`PROBE_TIMEOUT + GRAPH_SIZE_TIMEOUT + QUOTA_STATE_TIMEOUT + the 0.5 s margin` — 6.50 s)
no longer fit inside a `remaining` that is itself under 6.5 s, so the `allowance` term of the formula
above is pinned at 0.0 and cannot buy back the difference, which
is why what bounds the tail there is the QUOTA phase's own deadline read — the count cannot run in that
band at all — not the constant sum.
⛔ **Below the reserve two of those terms are also unreachable, and the allowance is a hard step,
not a gradient:** it is `max(0.0, min(knob, remaining − 6.5))`, so at `remaining <= 6.5 s` it is
exactly **0.0** — the probe is submitted and abandoned before its reachability query, `metrics` skips
the `graph_size` count (that branch is reached only when the probe was OBSERVED), and the 1.5 s
planned for that count is spent on nothing. What the tool then spends is the `quota` phase's
`min(3.0, remaining − the 0.5 s margin)` — i.e. exactly `remaining − margin` at or below 3.5 s of
remaining, and at most 3.0 s above that. The over-reserve is conservative (it can only shorten the
tail) and 6.5 s is where the observable flips. (An earlier revision of this note read the
reservation **backwards** and claimed the worst case was "up to 1.5 s short of the margin" — the
direction is the other way.)
With a warm projection the tool **responds without a refusal** at 2.5 / 1.5 / 0.6 s of remaining
deadline — with `status: "unknown"` and `setup_timeout_clamped: true` wherever the allowance is 0.0,
so "answers" there means "answers honestly that it could not measure", not "answers truthfully".
Without the pair, a fleet-wide "health is degraded to unknown" would move no counter at all (`errors`
covers a `graph_size` overrun of its OWN FULL budget, the standalone `serve_health` handler's 500
path, and any tool exception through `mcp_server._safe` — none of the three is a clamped-unknown —
and the `mcp_tool_call` telemetry row now reads `ok`). ⛔ **One shape is counted by NOTHING, and it is
worth knowing when you read these keys:** a `graph_size` count starved by a deadline-**reduced**
budget moves neither `errors` nor `health_setup_clamped` — the count is only reached when the probe
was OBSERVED (`ok is True`), and the clamp counter by construction requires an UNOBSERVED probe. Its
only signal is the per-call `graph_size_error` string, whose actual text is `graph_size not measured:
graph_size count exceeded its <N>s budget` — match on `count exceeded its`, because there is no bare
`graph_size exceeded` anywhere in the payload. The aggregate gap itself is tracked as **#12600**, so
it is a known hole rather than an oversight.

```bash
curl -sS https://api.premiselabs.co/health | jq '{breaches: .wait_bound_breaches.total, clamped: .health_setup_clamped}'
```

- `health_setup_clamped` is cumulative since process start, an `int | null`, and is **reported,
  never folded into `status`** — the same rule as the counter above (a cumulative counter must never
  pin the deployment degraded for the life of the process).
- **It counts the clamp COSTING AN OBSERVATION, not the clamp being applied.** While the seam
  enforces the bound, `remaining <= 10.0 s`, so the clamped allowance is always below the unclamped
  20.0 s and the clamp is active on essentially **every** MCP health call — a healthy store
  answering in 50 ms included. Counting that would make this key an MCP-health-call counter (100 %
  on a healthy process) and would leave a real degradation moving nothing, so the increment is gated
  on the probe coming back **unobserved** (it never reached the reachability query, #3683) **with the
  setup-timeout spelling**. ⛔ Both halves of that gate are load-bearing: a saturated worker backlog
  also reports unobserved, but there the store may be fast and the same call would be `unknown`
  under the unclamped allowance too — the clamp cost nothing — so counting it would send you to the
  wrong remedy. It is
  therefore the **three-term** gate — `setup_timeout_clamped: true` **and** the probe unobserved
  **and** the setup-timeout spelling — and it is NOT the per-call pair: a backlog refusal satisfies
  the pair and is deliberately excluded (see the bullet above). ⛔ **FOUR causes spell identically and
  it cannot separate them, so never read a rise as "the store is slow":** (1) a clamped allowance
  that the cold start overran; (2) a store too cold for even the **unclamped** 20.0 s (remedy: the
  store); (3) **the probe was granted a hard 0.0 s** — the dispatch had already spent more than
  `bound − reserve` before the handler, so a store answering in milliseconds comes back unobserved and
  moves this key (remedy: the dispatch's pre-handler latency, or #12481); (4) **the single probe slot
  was occupied**, so this dispatch spent its allowance waiting and never contacted the store (remedy:
  **probe capacity** — the #2850 single slot — which is exactly the remedy the backlog exclusion
  exists to protect). Cause (3) is **not** rare: it is the shape #10749 measured on the deployed
  process (~3.8 s of the 10.0 s bound gone before the probe's first byte ⇒ `remaining ≈ 6.2 s` ⇒
  allowance 0.0). It also means this key does **not** read `0` on every process whose stores are
  answering. ⛔ **And `/health` cannot tell you which cause it was:** the discriminating
  `setup_timeout_clamped_s` (`0.0` = the zero-grant arm) is on the **per-call `tortoise_health`
  response only** — the aggregate body carries this counter and no discriminating clamp marker — so
  from `/health` a rise
  is a rise, and attributing it needs the per-call payload: the logs carry nothing about this clamp
  (`record_health_setup_clamp` only increments the counter), and the `mcp_tool_call` row carries the
  tool name, its status, its latency, an error kind and a result count — never the payload.
- The hosted body carries it because it builds its own JSON (`tortoise/hosted_api.py`'s `health()`);
  `monitoring.serve_health`'s **`/health`** carries the same key from `monitoring.metrics()`. A `0`
  here is a measured zero (an unlabelled counter is exported from registration); `null` means the
  counter could not be READ — the same unread-versus-zero distinction as the `record` counters on
  this body, so `0` is never fabricated for a failed read.
- ⛔ **`TORTOISE_PROBE_SETUP_TIMEOUT` is a CEILING for this tool, not its spend.** The tool spends
  `max(0.0, min(knob, remaining − 6.5))`, i.e. at most ~3.5 s on a fresh dispatch and `0.0` once
  ~3.5 s of the dispatch is gone, so raising the knob past `bound − reserve` cannot widen this
  tool's window (it still governs the off-request-path selfhost refresher at full range). ⛔ **Below
  that ceiling the knob IS the spend, and raising it helps — on a dispatch whose deadline still
  leaves `knob + reserve`**: configured under 3.5 s (the documented minimum is 1.5 s) such a call
  receives it verbatim, no clamp marker fires, and the cold-start window is what you configured.
  The same configuration on a dispatch that has already burned seconds of its bound still clamps to
  `0.0` and marks it; the deadline decides what is left under the ceiling. A cold start that needs longer than the ceiling gets `status: "unknown"` with the marker,
  and making that reportable again is #12481.
  `probe_setup_timeout()`'s own docstring states the ceiling where the knob is documented.
- ⛔ A clamped probe's `graph_size_error` reads **"probe not observed (allowance clamped)"**, not
  "db probe failed": the probe was never given time, which is not a failed store. The parenthetical
  names which of **four** situations applied, and each routes to a different remedy:
  **"no allowance on this surface"** (`serve_health`'s own `/health`, where nothing is clamped),
  **"probe worker refused the submission"** (a saturated single-slot worker — `_WorkerBacklogFull`;
  a CAPACITY problem, and no allowance would have changed it), **"allowance clamped"** (the seam
  took budget away → #12481), and **"allowance not clamped"** (this call had its FULL budget and
  the probe still never reached the query — a cold store). The refusal arm is checked **before**
  the clamp comparison deliberately: a clamp is applied on essentially every seam-served call, so
  ordering it the other way labelled a saturated worker "allowance clamped" and sent an operator
  to #12481 for capacity — contradicting `health_setup_clamped`, which correctly does not count
  that refusal. A genuinely observed failure keeps the old message.
- ⛔ `serve_health`'s **`/metrics`** does **not** carry this JSON key: that endpoint is the Prometheus
  exposition (`generate_latest`), so the scrapable form is the family
  `tortoise_health_setup_clamped_total` (see the same warning for `wait_bound_breaches` above).

### 4.1.1b The capture gate's own signal — `capture` (#12992)

**Symptom this exists for.** A live agent's capture is refused and the agent's session is never
filed: the client logs `Hosted capture FAILED (HTTP 429 — "capture capacity saturated …")` and
nothing on the server side said how often that was happening. Measured 2026-11-16: two captures from
one session were refused on an idle-looking box, and the investigation into them could not answer
"what saturated the gate" from any surface — no counter existed.

The body carries

```json
"capture": {"in_flight": 0, "physical_workers_active": 0, "max_in_flight": 16, "workers": 4,
            "capacity_refused_total": 0,
            "last_refused_at": null, "refusing": false, "refusal_window_s": 300.0,
            "code": "capture_capacity_saturated", "retry_after": 30,
            "intake": {"enabled": true, "accepted": 0, "completed": 0, "failed": 0,
                       "rearmed": 0, "deferred": 0, "enrolled": 0,
                       "accept_failures": 0,
                       "last_accept_failure_at": null,
                       "last_accept_failure_code": null,
                       "rearm_failures": 0,
                       "last_failure_at": null, "last_failure_code": null,
                       "last_failure_status": null},
            "error": null}
```

⛔ **`capacity_refused_total` counts ANSWERED refusals only, and that distinction is #14707's.**
Since #14342 a capacity refusal over the ceiling is CONVERTED into a `202 accepted` — the turn is
taken and queued, so no client retried. The counter and `refusing` are therefore incremented by the
DOORS, at the point the `429` is actually answered, not by `_reserve_capture_slot`'s raise arm: a
saturated box that is accepting turns into the intake reads `refusing: false`, which is the truth.
`refusing: true` now means captures are being turned away.

⛔ **The `intake` block is the other half of the same read.** `accepted`/`completed`/`failed` are
counters since process start. `failed` carries `last_failure_code` + `last_failure_status` and
`last_failure_at` because a count alone never said WHY a turn was parked — and the published pair is a
curated CLASS, never the raw exception message (this block is unauthenticated and process-wide across
tenants; the full text is in the drain's server-side log line, #14707 review F1) — and `rearmed` beside it is what proves parking is not
terminal — a row parked on an org condition (quota, recording off) is put back in the queue after
`CAPTURE_INTAKE_REARM_AFTER_S` (30 min for the first three re-arms, then the single slow tier
`CAPTURE_INTAKE_REARM_SLOW_AFTER_S`, 6 h — two tiers, measured from `failed_at`, not a doubling curve). `deferred` counts
conditions put back WITHOUT spending an attempt (a busy box, not a broken item) — and read it as a
DEFERRAL EVENT count, not a turn count: a drain pass that yields under host pressure bumps it without
claiming or requeuing any row (one tenant + a 60 s sweep climbs it about once a minute while
`completed` stays flat, which is the signature of a saturated host; #17817). `accept_failures` /
`last_accept_failure_at` / `last_accept_failure_code` are the over-capacity ACCEPT door's own fault
channel: a `503 capture_intake_unavailable` that could not land a `202`, counted separately from
`failed` (which counts PARKED drain items) and published as a curated class only — so `accepted: 0`
beside breached `/v1/sessions` requests reads as "the door ran and failed" rather than "the door
never ran". `enrolled` counts
accepted turns recovered from the staging volume by the recovery pass — a non-zero `enrolled` means a
queue index was lost (a rebuild, a restart) and the bodies rebuilt it. A parked turn is also answerable
per tenant at the `status_url` the `202` returned (`extraction.phase: "failed"` with a scrubbed reason
and `extraction.next_attempt_after_s` computed from the row's own re-arm tier and `failed_at`).
`rearm_failures` counts re-arm passes that could NOT read the store: `rearmed: 0` alone cannot
tell "nothing was due" from "the re-arm path is broken", and `failed` counts parked TURNS,
not store faults — this is the counter that separates them.

⛔ **It is REPORTED, never folded into `status`** — the same rule as `wait_bound_breaches`. A full
gate refuses `POST /v1/sessions` while every other route (including `/health`) is healthy; restarting
the process would neither drain the extractions holding the slots nor clear a burst of arrivals.

**`/health.capture_stages` (#17817, Task 8)** is the capture ACK path's own stage attribution — the
`write_stages` block only sees the RECORD side, so a `record_write` p95 of ~2 s beside a caller-visible
10 s ack could not say where the rest went. It carries a bounded rolling window (`n` cumulative;
p50/p95/max from the latest 128 samples) for: `impl_entry` (transport budget already spent when the
handler reached the capture door), `capture_total` / `gate_only_total` (the door's own wall time,
one POPULATION per door arm so a fast passing preflight and a full capture never share one
percentile window; `errors` counts refusals and errors — the gate_only SUCCESS sentinel is not an
error), `gates` / `gates_preflight` (entry gates to the first-write
boundary), and per record leg `session_queue` / `session_run`, `event_queue` / `event_run`,
`source_queue` / `source_run` plus `embedding_run` — the QUEUE half being the capture-write pool's
wait before the worker starts (shared by 16 admitted captures against 4 workers). Additive and
reported only, never folded into `status`.

Four properties, because each is a different misread:

- **`refusing` is the WINDOW, `capacity_refused_total` is the HISTORY.**
  `capacity_refused_total` counts **capacity refusals only** — the `429` this gate raises at
  `in_flight >= max_in_flight` — cumulatively since process start and never resets. The gate's other
  refusal, the `409` duplicate-in-flight, is a DIFFERENT class and is deliberately NOT counted here
  (it is a concurrency condition, not saturation, so folding it in would make one label answer two
  questions). `refusing` is true only when the last CAPACITY refusal is within `refusal_window_s`
  (300 s — 10× the advertised `Retry-After`). Reading the cumulative total as "the gate is refusing"
  is the forever-red failure #10185 forbids. Sample twice for a rate.
- **`workers` is NOT `max_in_flight`.** The gate ADMITS **16** on the hosted app
  (`TORTOISE_CAPTURE_IN_FLIGHT`, a process-global int that defaults to 8, is
  clamped `[1, 16]`, and is staged at `16` by `deploy-hosted.yml` — #12992)
  while the pool RUNS 4 (`TORTOISE_CAPTURE_WORKERS`, clamped `[1, 8]`). Admission
  is a SLOT counter, released only when the extraction ends — not a worker slot —
  so on the hosted app up to **twelve** admitted captures can be holding slots
  queued behind the four running ones (`16 − 4`). `16 slots` does not mean
  sixteen extractions at once, and it does not mean four are waiting: it is
  twelve. `8` and `4` above are the CODE defaults, not a pinned contract:
  `tests/test_12992_capture_capacity_typed_refusal.py` pins the SEPARATION (a
  reader who saw only `max_in_flight` would overcount) with the ceiling
  monkeypatched, never the defaults; the app reads the staged 16, which is also
  the clamp ceiling.
- **A slot outlives the request.** The transport wait bound is 10 s, and a capture that breaches it
  is abandoned by the CLIENT while its worker keeps the slot until the extraction ends (up to ~800 s
  at a 16K budget). So a steady `in_flight` with a low arrival rate is the signature of long
  extractions, not of a flood.
- **`error` is `null` on a good read.** `null` on the counters means the read failed, not zero.
- **`physical_workers_active` is the PHYSICAL half of the same gate** (#17817). `in_flight` is a
  logical admission slot and is RECLAIMED by the watchdog when a capture overruns its bound — that
  says nothing about whether the pool thread it sits on is free (CPython cannot cancel a started
  thread). `physical_workers_active` counts pool threads actually RUNNING a capture callable and is
  released only when that callable returns, so `in_flight` low with `physical_workers_active` at
  `workers` is the signature of a reclaimed slot whose worker is still parked. Both keys are `null`
  on the degraded arm.

```bash
curl -sS https://api.premiselabs.co/health | jq '.capture'
# per machine (there is no /metrics on the hosted app — see §4.1.1's note):
fly ssh console -a tortoise-y4mjjq -C \
  "curl -s localhost:8000/health" | jq .capture
```

**The refusal itself is typed, on REST** (#12992). `POST /v1/sessions` answers `429` with
`{"detail": {"code": "capture_capacity_saturated", "message": …, "retry_after": 30,
"in_flight": n, "limit": n}}` **and** the `Retry-After: 30` header. A REST client must branch on
`detail.code` and wait at least `detail.retry_after`; prose-matching the message is not a contract
(#11225) — the message is kept **verbatim** from the pre-#12992 wording, so an old prose matcher
still matches, but it is not what a client should read.

**The SIBLING `409` on the same route is typed too** (#14700), in the same envelope: a duplicate
capture already in flight for that `session_id` answers `{"detail": {"code":
"capture_session_in_flight", "message": …, "retry_after": 30}}` with the `Retry-After: 30` header
kept — it is a same-key **concurrent writer**, so waiting for the winner to finish and retrying is
the correct client response. The route's OTHER `409` — `Session recording is disabled for this
team/graph` — carries `"code": "capture_recording_disabled"` in the same `{"code", "message"}`
envelope and no `retry_after`: it is an org policy that no retry clears, and publishing a wait for it
would invite exactly the bounded-backoff-then-drop path this issue is about. `detail.code` is what
makes that branch decidable; before #14700 **neither `409` carried a code**, so the log line
(`HTTP 409 retry_after=30s`) named no class — only the header's presence did, implicitly.

**The MCP twin is typed too, under DIFFERENT field names** (#11231). A refusal that carries a
class publishes **`error_code`** (the STRING class) beside `error` (the sentence) and `status`, and
a refusal that is **retryable** also publishes `retry_after` — not every classed refusal carries a
wait: the control-plane `503` has none (nothing to wait for), and a `402` is cleared by upgrading,
not by waiting. `code` is deliberately NOT the carrier: on the MCP envelope `code` is the NUMERIC
JSON-RPC vocabulary (`ERR_QUOTA = -32006`), and a door's class is a STRING, so one field cannot hold
both without one meaning silently changing. `error_code` is the house's existing field for a string
class (the `503 {error_code, message}` shape) — the two vocabularies stay separate. **Every other
key the door's `detail` carries is published too**, so read those from the door rather than from
this paragraph, which cannot enumerate them: an `ingest_rate_limited` 429 carries `scope`/
`resource`/`used`/`limit`/`unit`/`retry_after`, a `capture_capacity_saturated` 429 carries
`in_flight`/`limit`/`retry_after` (no `scope`/`resource`/`used`/`unit`), a capture points `402`
carries `resource`/`used`/`limit`/`estimate`, and the sibling **in-flight `409`** is typed on this
surface as well (`error_code: "capture_session_in_flight"` + `retry_after: 30`) — the
RECORDING-DISABLED `409` is typed too (`error_code: "capture_recording_disabled"`, no
`retry_after`), because a policy no retry clears must not advertise a wait. The envelope
carries no headers, so
before #11231 the wait was unrecoverable there and the class was lost. A `detail` that carries no
sentence is rendered as JSON (a mapping or a sequence, including FastAPI's 422 list), never as a
Python `repr` (`_render_detail` in `tortoise/mcp_server.py`).

A `429` here is a DEFERRAL, not a lost capture **so long as the drain runs**: the record is
on the client's durable substrate and the drain retries it (the cursor does not advance on a
refusal) — but a refusal with no drain behind it is deferred forever, which is the P0
condition #12992 measured: the cursor substrate EXISTED and a sweep had still shipped nothing,
its only trigger dying `cli_missing` where the CLI is absent. Check the TRIGGER (`sweep-status.json`'s
`reason`/`shipped`, plus `<spool-parent>/capture-status.log`'s `store-sync CLI resolved via …` line
(`~/.tortoise/capture-status.log` only under the default spool — the log sits beside the spool, so a
`TORTOISE_CAPTURE_SPOOL_DIR` override moves it) — `cli_missing`
now means NOTHING resolved, since a checkout recorded in `~/.tortoise/hook-src-dir` or
`$TORTOISE_SRC_DIR` is tried before giving up), never the directory: §3 of the research doc.

### 4.1.1c The OTHER half of the same breach — `wait_bound_starved`

**A breach has two outcomes and only one of them was visible.** The
`wait_bound_breaches` counter in §4.1.1 counts requests the bound **refused**. The
other outcome is the one where **no refusal was substituted** and the caller was
**served the handler's own answer, late** — usually because the event loop was
held by synchronous work (the `#10845` / `#4625` class: a blocking
FalkorDB/Redis connect, the registry build on `/v1/register`). The timer may have
fired and lost the race to a finished handler, or never have fired at all: the
field reports the OUTCOME, not whether a callback ran.

**Measured on 2026-11-17 (live sha `55ec2c71b165`):** a client was answered a
**401 at 20.27 s against the 10 s bound**, and `wait_bound_breaches.total` sat at
`0` throughout. Two separate blind spots, each deliberate on its own:

- the refusal counter is written only on the refusal path — a return from
  `mcp_auth.await_under_wait_bound` is not a breach decision point, so no
  refusal was substituted and nothing incremented it; and
- the refusal **share** (`refusals` on this body) was blind as well, because it
  divides by the ATTEMPT count and a `401` is in
  `_WAIT_BOUND_NON_DATA_STATUSES`, so it is not even in that denominator (an
  unauthenticated client must not be able to dilute the ratio).

So the field this section tells you to read for "is the bound honoured?" reported
a clean zero over a request that breached it by 2x. That is a **false PASS of the
instrument**, which is why the answered half now has its own channel:

```json
"wait_bound_starved": {"total": 0, "by_surface": {"mcp": 0, "rest": 0}, "error": null}
```

Same shape, same zero-padding and same `null`-never-`0` rule as
`wait_bound_breaches` — read them together and they are the two halves of one
question:

| field | what it means |
|---|---|
| `wait_bound_breaches` | the bound fired and the caller was **refused** (`-32009` / 504) |
| `wait_bound_starved` | no refusal was substituted and the caller was **served the handler's own result — or its exception (a late 500, or a committed head followed by the thrown error) — after the bound** — usually a blocked loop (the `#3718` class), also the case where the deadline fired but the handler had already finished |

⛔ **What this field is NOT (each a decision, not an omission) — and the one thing it does see:**

- **It never feeds `status`** — same rule as its sibling.
- **It never feeds the `refusals` window** (#12477). That window is a *refusal*
  share whose verdict 503s a deployment, and it measured its false-red in both
  directions; a served-but-late answer is not a refusal. Widening that ladder is
  a change to #12477's recorded decision, not to this instrument. The loop-block
  evidence it corroborates already has its own verdict-bearing surface here:
  `loop_blocks`.
- **It is not a refusal waiting to be written.** Never "fix" a starved breach by
  refusing after the fact: refusing a computed `401` 20 s in would hand the
  client a `Retry-After` for an auth failure it must not retry.
- **It does not count an exchange whose response HEAD reached the caller inside
  the bound.** The promise is about when the caller learns *something*, so a
  long-lived SSE stream that closes much later is not a breach — and `GET /mcp`
  is exactly that (fastmcp sends the headers immediately and holds the stream for
  the session's life), so counting on close would add one false `starved` per
  session. Both timing variants are pinned
  (`test_an_in_time_response_head_is_not_a_breach_however_late_the_body`). The
  comparison is against the budget the answer was actually served under — a cold
  start that #4055 RE-ARMS is measured against the re-armed budget, not against
  the original arrival. A response that has sent nothing when its budget expires
  is **refused** when the timer wins; when the loop was held instead, the same
  request is served late and IS what this field counts — the two outcomes of one
  breach, **unless the caller cancels first, which is counted in neither**
  (a deploy cancels every in-flight stream; booking that as breaches would read
  like a loop-block episode).

- ⚠️ **Coverage is NOT symmetric across the two children, so `mcp: 0` does not
  mean "no starved MCP breach".** The `rest` child counts every served-late shape
  except a cancelled one (see the cancellation note above) **and, on a #4055 cold
  start, a head emitted after the first budget but BEFORE the re-arm** (that
  lateness belongs to the drain, so such a caller is reported by neither
  channel — this is the second case in which the two channels together still do
  not see a late caller, and both are named here on purpose). The `mcp` child
  counts a `mcp`-labelled exchange the same way — **a pre-SSE stall whose head
  MISSED the budget IS counted as `mcp`** — but a streamable-HTTP tool call sends
  its SSE head *before* the tool is dispatched, so by this section's own head
  rule a tool call whose SSE head was already on the wire looks "served in
  time", and the dispatch seam — which does know the tool took 20 s — does not
  report here yet. For a starved MCP tool call, read
  `loop_blocks` (the blocked-loop evidence) and treat the seam wiring as the
  tracked residual.

- **It is not a refusal the MCP seam already sent in-band.** The dispatch seam
  refuses by RETURNING its `-32009` result rather than raising, so the outer
  boundary sees an ordinary late return for a request the caller was just
  refused; counted naively that is `breach +1, starved +1` for ONE request, and
  the served-answer channel reporting a refusal as a served answer. The seam's
  own claim flag is the abstention (measured and pinned).
- **It DOES see the re-armed cold-setup arm.** A cold start is exempt from the
  FIRST budget by decision (#4055): the one-time embedder load is drained outside
  it and the bound is re-armed for the request's own work. That first arm's
  lateness is designed and is not counted; the re-armed arm's is measured from
  the moment it was re-armed, so a request whose own work starves the loop inside
  the extended budget IS counted (an earlier revision muted the whole call once
  the exemption fired and lost a measured 10x breach — pinned by
  `test_a_starved_answer_inside_the_REARMED_cold_setup_budget_is_counted`).

A rising `wait_bound_starved` with `wait_bound_breaches` flat is the signature of
a **blocked event loop** on the data plane, not of a slow plane — check
`loop_blocks` beside it and read #4625/#3718 for the off-loop direction. It is
also why a deployment can look "healthy but slow": the bound is not being
enforced, it is being starved.

```bash
curl -sS https://api.premiselabs.co/health \
  | jq '{refused: .wait_bound_breaches.total, answered_late: .wait_bound_starved.total, loop_blocks: (.loop_blocks.episodes // .loop_blocks)}'
```

On `serve_health`'s `/metrics` the series is
`tortoise_wait_bound_starved_total{surface="mcp"|"rest"}`, both children declared
at import for the same absent-vs-zero reason.

### 4.1.1d The embedder's load state — `embedder` (#13674)

**Symptom this exists for.** Hybrid (keyword + vector) retrieval is OFF in production and every
published surface says `"status": "ok"`. The dense leg contributes nothing, reads silently fall back
to keyword-only, and the only evidence was a `fly logs` line — `embedder warm-up FAILED
(load_timeout)` — that nobody was watching for. Measured 2026-11-19: the boot load needs **156.5 s of
imports alone** on the production box against a **90 s** bound, and each abandoned attempt was never
reclaimed, which is what reached **3.66 GB** and got the process OOM-killed (the model is 432 MB —
not the cause).

The body carries

```json
"embedder": {"model": "BAAI/bge-small-en-v1.5", "available": true, "state": "ready",
             "last_error": null, "failure_kind": null, "cooldown_remaining_s": 0.0,
             "threads": {"threads": 1, "source": "default", "previous": null,
                         "applied": true, "env_vars": ["OMP_NUM_THREADS", "MKL_NUM_THREADS",
                                                     "OPENBLAS_NUM_THREADS"]},
             "load_timeout_s": 300.0, "load_elapsed_s": 39.3,
             "load_in_progress": false, "load_in_progress_s": null}
```

⛔ **It is REPORTED, never folded into `status`** — the same rule as `wait_bound_breaches` and
`capture`. An embedder that is loading or on cooldown means **keyword-only reads**, which is a state
the product is designed to survive and which #2952 already requires each read to DECLARE
(`declared_retrieval_kind`). Folding it in would pin a deployment degraded for the life of the
process after one failed load (#10185) and put a restart loop's worth of `503`s on the deploy gate.

Four properties, because each is a different misread:

- **`load_in_progress_s` is the field to read DURING a slow start.** `load_in_progress` is a bool, so
a 4 s attempt and a 290 s attempt of the same 300 s bound render identically — and they call for
opposite decisions. `load_in_progress_s` is the in-flight attempt's elapsed seconds (`null` when none
is running, `null` after a FINISHED load too — the start timestamp outlives its attempt, so the
running thread is the authority). It is the in-flight attempt's OWN elapsed time; the bound to compare
it against is `load_timeout_s`, which is the CLASS default — an attempt a caller started with
`get(load_timeout=…)` runs under THAT bound instead (`embeddings.py::status`). True and harmless on
the shipped path (the pre-warm takes the default), but the comparison is only exact there.
- **`load_in_progress_s` PAST `load_timeout_s` means the attempt was ABANDONED** — the caller already
returned `None` at the bound and the loader is still importing. The guard then refuses to start a
second attempt for as long as that thread lives, and the leg stays keyword-only. The tuple to match
is `failure_kind: "load_timeout"` + `load_in_progress: true` + `load_in_progress_s` past the bound —
**whichever of the two `state` words accompanies it**: `cooldown` while the 60 s negative-cache
window is live, and `unavailable` once it expires with no `get()` in between, which is the reading a
quiet box shows because a `/health` poll never re-stamps it. ⛔ A `get()` **inside** the window is
refused by the outer negative cache (`embeddings.py:1210-1215`) and does NOT touch the stamp, so
traffic running inside the window does not hold it open: it is re-armed by the first `get()` AFTER
expiry, i.e. the reclaim refusal (`:1245`) — which is what makes `cooldown` recur on a busy box.
⛔ Do not read the in-flight bullet's
“wait, it is RUNNING” mapping on this tuple: `load_in_progress_s` past the bound is the one case
where the attempt is already dead to its caller. This resolves BY ITSELF when the thread exits (the
guard clears, and the next `get()` retries once the cooldown has passed).

A reading that stays past the bound for minutes is a WEDGED import, and that does not resolve without
`fly machine restart` — read the boot log for the bound it hit, then check the image layer/page-cache
path, not the app. ⛔ But establish that it is wedged from OUTSIDE this block first: the elapsed time
is wall-clock since the attempt started, so `status()` cannot tell a slow-but-advancing import from a
stuck one, and a starved loader may legitimately overrun (`#13674`'s bound exists because the measured
COLD cost is 195.8 s — 156.5 s of imports alone plus a 39.3 s construct — and 300.0 ≈ 195.8 × 1.53).

⛔ **Three routes that look like evidence here and are not.** (1) **An absence of further `embedder:`
lines.** The LOADER logs nothing between the timeout line and the load finishing or its overrun
ending — silence is the expected state either way. The one line an overrun produces WHILE IT IS STILL
RUNNING comes from the READ path, not the loader (`a previous load attempt is STILL RUNNING
(<elapsed>) — refusing to start a second one`, at most once per 60 s cooldown while traffic asks for
an embedding), and its growing `elapsed` is the same wall-clock — so seeing it repeat is NOT progress.
(2) **`faulthandler`.** Nothing here enables it: no `faulthandler.enable()`, `PYTHONFAULTHANDLER`
unset in `fly.toml`/`Dockerfile.hosted`/`entrypoint.sh`, and the repo's only registrar
(`tools/embedder_provision.py`) is a CI tool that is not in the image — so a fatal signal prints no
Python traceback either, and `kill -ABRT` kills the PROCESS (a machine exit and a cold start), not
just the load. (3) **An in-process `sys._current_frames()` dump from a fresh interpreter** sees its
OWN frames; `monitoring.py`'s capture samples the LOOP thread and only after
`LOOP_BLOCK_SAMPLE_AFTER_S`, while the load runs on its own `tortoise-embedder-load` thread.

The route that works is a stack from OUTSIDE the process. `py-spy` is what this runbook has used
elsewhere, but ⛔ **the image does not ship it** (no dependency in `requirements.txt`,
`Dockerfile.hosted` or `entrypoint.sh`), so install it on the machine first —
`fly ssh console -a tortoise-y4mjjq -C "pip install py-spy && py-spy dump --pid <uvicorn pid>"` — which
needs runtime egress to PyPI (the same sandbox that could hang a runtime HF download,
`Dockerfile.hosted`). A restart on this reading throws away an import that may be about to finish and
re-pays the whole cold cost, so get the stack first.

- **`state` is the summary; `failure_kind` is the cause.** `ready` / `cooldown` / `unavailable`, with
`failure_kind` a member of `FAILURE_KINDS` (`tortoise/exceptions.py`) — as THIS surface publishes it,
`load_failed` (the common one: an import/construct failure in an installed dependency chain),
`load_timeout` or `not_installed` — or `null` before any attempt records a cause. Point at that
declaration rather than re-typing a copy here: it is the ONE set the producer literals are pinned
against. `model_unavailable` is a member of the vocabulary but NOT a value THIS field holds — it is
the translation fallback (`embeddings.py::_as_failure_kind`), i.e. the kind a REFUSAL carries when
nothing was recorded; likewise `no_embedder` / `load_in_flight` are LEG-TRACE words translated at that
same seam, not failure kinds — publishing one of those here is the #5275/#13528 conflation. `oom` is
not a member at all: a process killed for memory records nothing, so read the machine for that, not
this field. `unavailable` with `failure_kind: null` is TWO states, and `load_in_progress` separates
them — `load_in_progress: false` means no attempt has run in THIS process yet (a fresh boot before
the pre-warm landed) and is not a failure, while `load_in_progress: true` means a first load is
RUNNING at this very moment and `load_in_progress_s` is the number to read. A fresh deploy's first
read lands in that second state (the pre-warm is a thread started at lifespan), so calling it "no
attempt yet" sends an operator hunting a pre-warm that is 190 s into its own 300 s bound.
- **`load_timeout_s` is the bound the PROCESS applies**, and it must read `300.0` on this image. A
`90.0` here is a pre-#13692 binary still deployed, which is the whole outage.
- **`threads` is the intra-op pin** (#10296), published for the same "why is this host slow" question;
`null` before any load attempt.

⛔ **`available: null` is NOT "the model is unavailable" — it is "this block could not be read".**
If `status()` itself raises (an embeddings import half-written by a deploy, a partial wheel), the
block still arrives — with the SAME key set, every value `null`, plus `error`
(`hosted_api.py::_embedder_health`, its never-raise arm) — and `/health` is still a **200**. Read it
as INCONCLUSIVE: `available: false` means the dense leg is down **and measured** (then read `state`
and `failure_kind`), while `available: null` means the reading failed and this process knows
nothing about the leg. Check `error` and the process's own logs; do NOT page on `available` alone,
and do not read `null` as "no attempt yet" — that reading is `available: false` with
`state: "unavailable"`, `failure_kind: null` and `load_in_progress: false`. All four terms are
needed: drop `failure_kind` and the same tuple describes a load that FAILED and whose 60 s
cooldown has since expired (#13819 review).

```bash
curl -sS https://api.premiselabs.co/health \
  | jq '.embedder | {available, state, failure_kind, load_timeout_s, load_in_progress_s}'
```

The boot half of the same question is a log line, not this block: `entrypoint.sh`'s
`_prewarm_embedder` prints `embedder boot pre-warm OK` with a staged breakdown (`torch_import_s` /
`st_import_s` / `construct_s` / `encode_s`), or a WARNING naming the bound it hit. `fly logs` is the
only reader for THAT — the block above is what answers "is the leg up NOW".

### 4.1.1e Where the encode RUNS, and whether batching is helping — `embed_seam` (#14186)

**Symptom this exists for.** The query's embedding runs **inside the request**, on the same shared
cores that serve everything else, and it costs **2-4 s** there (`embed_encode` measured at
2,078-4,003 ms inside a live search). Every comparable puts that step behind a worker, a
purpose-built index or an API. Moving it is one seam and one batching layer, and without this block
the migration is unauditable from outside the process: a lever that says `worker` and a process that
is quietly still encoding in-process look identical on every other surface.

The body carries

```json
"embed_seam": {"backing": "inprocess", "max_wait_ms": 0.0, "max_batch": 32, "timeout_s": 30.0,
               "last_decline": null, "last_decline_age_s": null, "injected": false,
               "backing_state": {"backing": "inprocess",
                                 "encoder": "EmbeddingModel (in-process)"},
               "latency": {"submissions": 0, "batches": 0, "coalesced": 0, "declines": 0,
                           "median_batch": null,
                           "collect_ms":{"n": 0, "window": 0, "p50": null, "p95": null, "max": null},
                           "wait_ms":   {"n": 0, "window": 0, "p50": null, "p95": null, "max": null},
                           "encode_ms": {"n": 0, "window": 0, "p50": null, "p95": null, "max": null},
                           "batch_size":{"n": 0, "window": 0, "p50": null, "p95": null, "max": null},
                           "query_cache": {"entries": 0, "bytes": 0,
                                           "max_entries": 512, "max_bytes": 10000000,
                                           "ttl_s": 300.0, "cache_hits": 0,
                                           "cache_misses": 0, "evictions": 0,
                                           "expired": 0},
                           "adaptive_zero_timer_batches": 0},
               "latency_stale": false,
               "backings": {"inprocess": {"max_wait_ms": 0.0,  "selected": true,
                                          "latency": null, "latency_stale": false},
                            "worker":    {"max_wait_ms": 20.0, "selected": false,
                                          "latency": null, "latency_stale": false},
                            "external":  {"max_wait_ms": 20.0, "selected": false,
                                          "latency": null, "latency_stale": false}},
               "write_lane": {"backing": "inprocess", "independent": false,
                              "chunk_size": 8, "host_backpressure": true,
                              "yield_ms": 250.0, "queued": 0,
                              "submissions": 0, "chunks": 0, "declines": 0,
                              "overload_yields": 0,
                              "queue_ms": {"n": 0, "window": 0, "p50": null, "p95": null, "max": null},
                              "encode_ms": {"n": 0, "window": 0, "p50": null, "p95": null, "max": null},
                              "yield_wait_ms": {"n": 0, "window": 0, "p50": null, "p95": null, "max": null},
                              "chunk_sizes": {"n": 0, "window": 0, "p50": null, "p95": null, "max": null},
                              "async_queue": {"enabled": false, "max_size": 1024,
                                               "queued": 0, "in_flight": 0, "enqueued": 0,
                                               "completed": 0, "dropped_full": 0, "failed": 0,
                                               "oldest_pending_s": null, "last_error": null}}}
```

**`write_lane` (#16528) is additive write-lane telemetry.** Queries are drained strictly ahead of
queued write chunks; a write batch is split into bounded chunks so arriving queries interleave,
and the write lane alone yields under host CPU overload (`cpu-steal` / `cgroup-throttled` /
`load-above-cpus`) for at most `TORTOISE_EMBED_WRITE_YIELD_MS` on the collector condition variable.
Its counters/timings never mix into the query-only `latency` block.

**`write_lane.async_queue` (#16529, extended #17955) is the bounded async write-embedding queue's additive
block**, nested inside `write_lane` so `_EMBED_SEAM_HEALTH_KEYS` is unchanged. It is OFF by
default (`enabled: false`, the synchronous write path is byte-for-byte untouched). With
`TORTOISE_EMBED_WRITE_ASYNC=1` the derived `:Subject` / `:Object` folds defer their encode
to one daemon consumer draining through `encode_texts` (so queries still preempt, chunks
stay bounded, the host-overload yield still applies, and `TORTOISE_EMBED_WRITE_BACKING=external`
still serves writes off the shared query collector). **#17955 extends the deferred set to the
record's DERIVED embedding columns** for `SubjectAdded`, `ObjectRegistered`, and `EventRecorded`
when the record owns the vector (the graph mirror is retired) and the `#5008` text gate admits it:
the record row is written with `embedding = NULL` first and a post-commit async job lands the
vector through a tenant-scoped, freshness-guarded `UPDATE`, metered on
`async_queue.enqueued/completed/failed`. ⚠️ **Required-sync residual, deliberate:** `:Point`
truth vectors (`PointAdded`/`OperatorAdded`/`TurnsRecorded`) and `PointRevised` stay synchronous
because #5004 presence-is-ownership, #4194 capture read-your-writes, and #4208 revise semantics
require the vector before the write returns; `DocumentCreated`/`SourceCreated`/`SourceVersioned`
also stay synchronous because a source URL-variant/owner write resolves to a different row key
than the raw record key. The audit is recorded on #17955. The deferred submission happens AFTER the
derived fold's `MERGE`, so the deferred write finds its node; a process-local per-node write
generation lets a synchronous fallback bump the counter so an older deferred vector skips the
overwrite rather than clobbering it (cross-process writes are not covered by that guard). The queue is
in-memory coordination and is NOT a store: a full queue increments `dropped_full`, a failed
encode/callback (or a pending item declined by a stopped/timed-out shutdown) increments `failed`
and sets `last_error`, both call the caller's `on_decline`, and a latched warning names the
recovery tools — `tools/record_vector_backfill.py` (record rows) and
`graph-scripts/backfill_embeddings.py` (graph nodes). A queue decline that the fold answers with a
synchronous fallback does not emit that warning (the row is embedded); a pending item dropped by a
stopped/timed-out shutdown does, because the row genuinely remains vectorless. `oldest_pending_s` is the queue-lag
telemetry — the age of the oldest OUTSTANDING item (the pending head, or the
in-flight item when the pending queue is empty; null only when nothing is
queued or in flight); `hosted_api`'s lifespan teardown drains the queue
bounded, and `embed_seam.reset_seam()` drains and clears it.

**Spare-capacity offload at `$0/mo` (#16529).** `tortoise/embed_http_server.py` is a
stdlib-only `ThreadingHTTPServer` speaking the same vendor-neutral contract as
`ExternalBacking`, deployable on a spare cmux cloud cell (no Fly hardware added):

```bash
# on a spare cell (the model preloads once; /health answers 503 until it is ready)
python -m tortoise.embed_http_server --host 0.0.0.0 --port 8765 --token "$EMBED_TOKEN"
# on the write lane:
fly secrets set TORTOISE_EMBED_WRITE_BACKING=external \
  TORTOISE_EMBED_WRITE_EXTERNAL_URL=http://<spare-cell>:8765/embed \
  TORTOISE_EMBED_WRITE_EXTERNAL_TOKEN="$EMBED_TOKEN"
```

It fails closed: `400` on invalid JSON / non-string texts / model mismatch, `401` on a
missing or wrong `Bearer` token (`hmac.compare_digest`), `413` when `len(texts)` exceeds
`max_batch` (default 32), `503` while the encoder is cold, and `500` on an encode failure
(counted in `errors`). `GET /health` returns `503 {"status": "cold", "ready": false, ...}`
until loaded, then `200 {"status": "ok", "ready": true, "model": ..., "dim": ...,
"requests": ..., "texts": ..., "errors": ...}`. See `#7795`: a dead endpoint fails closed —
no silent in-process fallback.

**Every `backings[*]` entry carries the SAME four keys** — `max_wait_ms`, `selected`, `latency`,
`latency_stale` — whichever backing is selected. The last one answers, per backing, the same
question the top-level `latency_stale` answers for the live one, so a consumer that reads a fixed
shape never has to branch on which lever is set.

**`backings` lists all three whatever is selected.** The issue's indicator is p50/p95 **per
backing**, and a table that only appeared once you had already switched could not answer "would the
other one be better" — the question an operator asks *before* switching. A backing that has not run
in this process reports `latency: null` and `null` percentiles, **never 0**: "never observed" and
"cost nothing" are different claims, and a dashboard that cannot tell them apart reads an unwarmed
process as an infinitely fast one. A backing that ran EARLIER and was then replaced keeps its last
observation set with `latency_stale: true` — those samples belong to a collector that has since been
retired, so read them as "this is what it did last time", not as "this is what it is doing now".

⛔ **It is REPORTED, never folded into `status`** — the same rule as `embedder`, `capture` and
`wait_bound_breaches`. A deployment serving identical vectors in-process is not degraded, and a
`worker` backing is not a verdict either. The caller-facing contract for a dense leg that cannot run
is #2952's per-read declaration, and this change does not touch it. If the IMPORT of
`seam_status` fails, or calling it raises out of it, the block arrives with the SAME key set, every
value `null`, plus `error`, and `/health` is still a **200** — read `backing: null` as INCONCLUSIVE,
never as "in-process". ⛔ There are **two** degraded arms and their TRIGGERS differ, so read `injected`
by trigger: when a read INSIDE `seam_status()` raises, `embed_seam` answers its own arm, which
reports `injected` from **module state** (`true` if a test installed a backing — the field is a fact
about the process, not about the failed read); when the import fails or the call raises out of the
module altogether, `_embed_seam_health` publishes every key as `null`, `injected` included. In both,
`error` is the verdict and `backing: null` means the seam could not be described — never "no encoder".

#### The levers

| variable | default | what it does |
|---|---|---|
| `TORTOISE_EMBED_BACKING` | `inprocess` | `inprocess` · `worker` · `external`. Unset ⇒ `inprocess`, the pre-#14186 path. |
| `TORTOISE_EMBED_MAX_WAIT_MS` | per backing (below) | The query-batching collection window, in ms. ⛔ Refused unless FINITE and ≤ 60000: an `inf`/`1e9` window makes the collector's deadline infinite and the ticket's valve unbounded (`inf >= 0` passed the old guard). |
| `TORTOISE_EMBED_MAX_BATCH` | `32` | A batch fires early when it reaches this. |
| `TORTOISE_EMBED_QUERY_TIMEOUT_S` | `30` | The bound on ONE fired request (worker / external round trip). |
| `TORTOISE_EMBED_WORKER_SOCKET` | a `0700` directory this process mints (`$TMPDIR/tortoise-embed-worker-<pid>-*/embed.sock`) | Where the worker listens. The private directory is not decoration: readiness is the path's EXISTENCE, and a shared directory would let any local user create it first. An explicit path here is honoured verbatim — and the CLIENT verifies the answering peer's uid (`SO_PEERCRED`) after `connect`, so an operator-pointed shared path cannot be hijacked by a foreign process **on a kernel that reports the credential (Linux)**. ⛔ Where it does not (macOS's `LOCAL_PEERCRED` is not implemented here) the client cannot check and says so once in its log: the defence there is the `0700` directory alone, so an explicit path on such a host is only as private as the directory the operator put it in. |
| `TORTOISE_EMBED_WORKER_STARTUP_S` | `600` | How long a worker may take to become READY (cold import + model load). Never the per-request budget. |
| `TORTOISE_EMBED_WORKER_REQUIRE_PEER` | unset | Read by the WORKER process. Unset ⇒ a kernel that reports no peer credential (e.g. macOS, whose `LOCAL_PEERCRED` is not implemented here) is WARNED about once and allowed, on the strength of the private directory. Set to `1` ⇒ such a peer is REFUSED. ⛔ It covers ONE direction: it runs in the process that BOUND the socket, so it refuses foreign CLIENTS — it cannot stop a foreign process that binds the shared path FIRST (that process is the server, and its own check is the attacker's code), and on a kernel that cannot report the uid it refuses every legitimate client too, so the worker backing stops serving rather than hardening. The client's own `connect`-side check cannot be configured at all. Where the path is shared and the kernel reports no `SO_PEERCRED`, **leave the path unshared** — that is the only remedy for the bind-first direction. |
| `TORTOISE_EMBED_WORKER_PYTHON` | the parent's `sys.executable` | The worker must import the SAME tortoise and extras — a different interpreter is a different encoder. |
| `TORTOISE_EMBED_EXTERNAL_URL` / `_TOKEN` / `_MODEL` | unset | The remote endpoint, an optional `Bearer`, and the model id to ask for. |
| `TORTOISE_EMBED_WRITE_BACKING` | inherits `TORTOISE_EMBED_BACKING` | Independent write-lane backing (`inprocess` · `worker` · `external`). `external` serves writes over HTTP and an independent `worker` serves them in its own process, both off the shared query collector so a write boot never stalls live queries; a dead write backing fails closed (#7795). |
| `TORTOISE_EMBED_WRITE_EXTERNAL_URL` / `_TOKEN` / `_MODEL` | fall back to `TORTOISE_EMBED_EXTERNAL_*` per field | Write-lane external endpoint credentials/model. |
| `TORTOISE_EMBED_WRITE_CHUNK_SIZE` | `8` | Max texts per write chunk, clamped `1..TORTOISE_EMBED_MAX_BATCH`. |
| `TORTOISE_EMBED_WRITE_HOST_BACKPRESSURE` | on | Yield the write lane under host CPU starvation (`cpu-steal`, `cgroup-throttled`, `load-above-cpus`); never throttles queries. Monitoring errors fail open. |
| `TORTOISE_EMBED_WRITE_YIELD_MS` | `250` | Bounded per-chunk host-overload yield; an arriving query wakes it immediately. |
| `TORTOISE_EMBED_WRITE_ASYNC` | off | `1` arms the bounded async write-embedding queue (#16529/#17955); unset/falsy preserves the synchronous write default. Deferred: derived `:Subject`/`:Object` folds and (when the graph mirror is retired and the #5008 gate allows the text) the record's derived `subject`/`object`/`event` columns. Point truth, turns, PointRevised, and source/document columns remain synchronous — see §4.1.1e. |
| `TORTOISE_EMBED_WRITE_QUEUE_MAX` | `1024` | Bounded queue depth for the async write-embedding queue; a full queue declines non-silently (`dropped_full`, `on_decline`) and the fold answers with a synchronous encode (no repair hint for that submit-time decline — §4.1.1e). |
| `TORTOISE_EMBED_QUERY_CACHE_MAX_ENTRIES` | `512` | Bounded query-embed LRU/TTL cache entry cap (#17955). Keyed by backing identity (URL/model/format/pooling or local model identity) + whitespace-normalised query; a hit answers with no network RTT. |
| `TORTOISE_EMBED_QUERY_CACHE_TTL_S` | `300` | TTL for a cached query embedding; `0` disables caching. |
| `TORTOISE_EMBED_QUERY_CACHE_MAX_BYTES` | `10000000` | Estimated-memory cap for the query-embed cache (RSS bound). |
| `TORTOISE_EMBED_COALESCE_IDLE_BATCHES` | `3` | Consecutive singleton query batches before adaptive zero-timer firing removes the fixed collection window; a multi-ticket batch resets it (`0` disables). |
| `TORTOISE_EMBED_EXTERNAL_CONNECT_TIMEOUT_S` | `2` | Connect-timeout ceiling for external HTTP embed calls (always additionally capped by the remaining request budget). |
| `TORTOISE_EMBED_EXTERNAL_CIRCUIT_FAILURES` | `3` | Consecutive eligible external failures/timeouts before the circuit opens (`0` disables); an open circuit fails fast with no network call and recovers after a half-open probe. |
| `TORTOISE_EMBED_EXTERNAL_CIRCUIT_COOLDOWN_S` | `5` | Seconds an open external circuit refuses calls before allowing a probe. |
| `TORTOISE_EMBED_EXTERNAL_FAST_DECLINE_S` | `0.15` | Remaining query-embed budget below which an external call declines fast WITHOUT opening a request (cache hit still wins); calibrated above the measured ~139 ms p50 external RTT. `0` disables. |

All of them are re-read **per call**, so a test or an in-process bulk job can retarget the seam
without a restart — except `TORTOISE_EMBED_WRITE_QUEUE_MAX`, which is read when the process-wide
`WriteEmbedQueue` is constructed on first use; changing it takes effect only after
`embed_seam.reset_seam()` / `shutdown_write_async()` rebuilds the queue (a new queue bound, not an
in-place resize). ⛔ A SERVER cannot: it cannot acquire a new environment, so changing a lever on a
deployed machine means rolling it (see "Rollback is one variable" below).

#### Default posture, stated

- **`inprocess` — the collection window is 0 ms.** A warm encode is 25-43 ms (#13224's measurement),
  so a 20 ms window would be a *comparable addition* to the very latency it is meant to hide.
  Delaying every query to batch it is a bad trade at that scale. ⛔ **0 is not "batching off"**: the
  collector still takes whatever arrived while the previous encode ran, so a loaded process
  coalesces and an idle one never waits — continuous batching at no admission cost.
- **`worker` / `external` — 20 ms**, because there the marginal request cost is a round trip and
  20 ms is noise beside it. 20 is inside the issue's stated `<= 50 ms`.

#### Rollback is one variable

```bash
fly secrets set TORTOISE_EMBED_BACKING=inprocess    # or `fly secrets unset` it — same thing
```

⛔ **AND A NON-`inprocess` BACKING DISABLES THE IN-PROCESS WARM-UPS BY ITSELF.** Both eager loads
that put the encoder in the SERVING process are gated on the seam's backing, so choosing `worker` or
`external` removes the copies rather than adding to them (#14186 review F5):

- the **lifespan pre-warm** (`hosted_api`, thread `embedding-prewarm`) is skipped and logs one line
  naming the backing;
- the **engine-init kick** (`TortoiseSDK._get_proj` → `EmbeddingModel.start_warm_up`, thread
  `tortoise-embedder-warmup`) is skipped too.

Both existed only to make the *in-process* forward pass warm; with the encode elsewhere they are
432 MB resident that nothing consults (3.66 GB with two overlapping loads, #13674). No lever has to
be set: the gate is `embed_seam.encodes_in_process() or
embed_seam.write_encodes_in_process()`, read from the `TORTOISE_EMBED_BACKING` /
`TORTOISE_EMBED_WRITE_BACKING` values — a remote query lane with an independent
`inprocess` write lane STILL runs the forward pass here, so it keeps the warm-up on.
⛔ The gate is on those KICKS plus the two READINESS BOUNDS
(`EmbeddingModel.await_write_ready_reason` / `await_read_ready_reason`), because with the encoder
elsewhere their only effect was to start a local load and then decline the write that triggered it.
It is deliberately NOT inside `start_warm_up` itself — those bounds read that call's return value as
"a load is in flight", so a skip inside it would turn a healthy local load into a decline.

⛔ **A bounded WRITE declines — `backing_cold` — while the backing is BOOTING, and pays nothing.**
`encode_for_row(bounded=True)` keeps #13224's promise (a create never waits for setup it did not
trigger): if `embed_seam.write_backing_booting()` is true (the write lane's own
phase — `backing_booting()` when both lanes share a backing) the derived row is stored
without a vector and
`graph-scripts/backfill_embeddings.py` re-encodes it once the backing answers. The alternative —
carrying on into the seam — would charge the worker's BOOT to the create (#4055/#13224 forbid
exactly that), so it is refused by design. ⛔ The predicate is the BACKING's phase, not the lever:
a WARM `worker` (or `external`, which is a round trip with no boot) answers ready and the encode goes
through the seam in milliseconds — declining on the lever alone would have stored no derived vector
for the LIFE of the process. "Booting" is readiness's own conjunction, so it also covers a worker
that DIED or lost its socket (the next encode respawns it), and the decline is decided before the
local fast paths — a process that happens to hold a loaded local model (entity resolution loads one
even under `worker`) must not answer for an encoder it does not serve with.

⚠️ **THE BUDGET COVERS `bounded=True` ONLY — the RECORD-TRUTH writes still pay the boot.**
`compute_embeddings` (no `bounded` opt-in at all — that lever is `encode_for_row`'s, default `false`)
has no such bound, and it must not: a Point's vector is stamped into the journal with PRESENCE IS
OWNERSHIP, so declining it would record an explicit CLEAR that a rebuild reproduces. On `worker`
those calls block on the seam, which waits out the boot under
`TORTOISE_EMBED_WORKER_STARTUP_S` (600 s); on `external` they block on the ROUND TRIP, bounded by
`TORTOISE_EMBED_QUERY_TIMEOUT_S` (30 s) — there is no boot to wait for, which is why
`backing_booting()` answers `False` for it. So the first create/update/capture after a deploy can be
slow rather than wrong. That is the deliberate trade, not an oversight. ⚠️ **And it is not only
`compute_embeddings`:** the write paths that deliberately bypass the `#13224` gate —
`encode_batch_for_store`'s turn writers, and `graph-scripts/backfill_embeddings.py` — reach the same
`_ensure_started` under the same 600 s budget. Local write chunks queue through
`_Collector.submit_write`, whose valve is sized for the boot phase (so it does not
shorten the 600 s boot), while an independent `external` / `worker` write backing runs
directly on the caller's thread off the collector. Pre-seam the equivalent cold path was
`EmbeddingModel.get()`, bounded by `_LOAD_TIMEOUT_S` (300 s); the 600 s branch is new, so a backfill
run started against a cold `worker` is the slow case to expect, not a hung one.

⚠️ **NOTHING WARMS THE WORKER AT BOOT TODAY.** The lifespan pre-warm is skipped on `worker` /
`external` (it would load a local copy), and no equivalent kick boots the *worker* — so the first
encode after a deploy or a lever change is the one that pays the boot: bounded writes decline until
it lands, and record-truth writes block on it. A boot-time worker warm is a known follow-up, not
something this section promises.

⚠️ **WHAT THE GATE DOES NOT REMOVE — read this before promising an RSS drop.** A few residual paths
still encode IN-PROCESS and call `EmbeddingModel.get()` synchronously rather than going through the
seam: entity resolution and the cross-lens pass arrive via `embeddings._encode`, and the READ-MISS path
does too — `fallback_snapshot.build_snapshot` / `_encode_query` call `EmbeddingModel.get()` directly, so
the first search against a fresh or empty graph pays the load on its own thread (`embed_seam`'s
`encodes_in_process` docstring names this `fallback_snapshot` residual too, which is why the two docs
must not disagree about it). With `worker` /
`external` those are no longer warmed at boot, so the FIRST such call pays the cold load
(13.5 s warm cache, ~57 s cold, `_LOAD_TIMEOUT_S` 300 s) on its own request thread. Routing them
through the seam is a behaviour change, tracked separately; until then the serving process still
loads the encoder **lazily** on that path, and the RSS claim in this section is about the two EAGER
copies (and the readiness kicks), not about every copy ever created.

The **boot page-cache warm** (`entrypoint.sh`, a throwaway process before `exec`) is deliberately NOT
gated: it is not resident, and under `worker` it still helps — the worker loads the same model from
the same interpreter and reads those pages warm.

The next encode returns to the pre-#14186 path: the same `EmbeddingModel.get()` +
`ensure_embed_threads()` + `model.encode(list)` call, the same thread pin, the same decline
semantics. Nothing has to be reverted in code and **no state is left behind that a restart would
need**. A `worker` backing is terminated cleanly when the lever moves (its socket is removed and its
process is waited on), so rollback does not leave a 432 MB orphan.

⛔ **A secret change RESTARTS the machines — that is how the new value reaches the process.** The
per-call read below is real, and it is what lets a test or an in-process bulk job retarget the seam,
but a running server cannot acquire a new environment: `fly secrets set/unset` rolls the machines,
and an export in a `fly ssh console` shell never reaches the server process. So the rollback IS one
variable and does NOT need a code revert — but it does reboot, and the boot has to be waited out.
Verify with `jq .embed_seam.backing` before declaring the rollback done, not from the shell's own env.

#### Reading it

```bash
curl -sS https://api.premiselabs.co/health \
  | jq '.embed_seam | {backing, max_wait_ms, last_decline,
                       collect_p95: .latency.collect_ms.p95,
                       wait_p95: .latency.wait_ms.p95, encode_p95: .latency.encode_ms.p95,
                       batches: .latency.batches, coalesced: .latency.coalesced}'
```

- **`collect_ms.p95` against `max_wait_ms` is the bound's own proof.** A p95 at or under the window
  says the hard maximum wait is being honoured; a *max* well above it means the collector is being
  starved, which is the one way the bound can slip without the number changing.
- **`wait_ms` is NOT that number — it is end-to-end latency.** `wait_ms` runs from the ticket's
  SUBMISSION to its batch firing, so it also carries however long the ticket queued behind an
  in-flight encode. On the `inprocess` default the published bound is `0.0`, so every non-zero
  `wait_ms` would "exceed" it while the bound is perfectly healthy: read `wait_ms` as the latency a
  caller felt, and `collect_ms` as the part the window is responsible for. (Measured on the 0 ms
  default: `coalesced` rises while `collect_ms` stays ~0 — the coalescing is queue-behind-encode,
  which adds no admission wait — review F5.)
- **`latency_stale` says whether the two blocks above are the CONFIGURED backing's.**
  `backing` is always the configured choice; `backing_state.backing` names the backing the state and
  the distributions actually describe. Between a lever flip and the next encode those are two
different backings, and `latency_stale: true` marks it — the next encode pays the switch (a boot,
  for `worker`). Read `latency_stale: true` as "this is what the OLD backing was doing", which is
  exactly the read a rollout verification makes; a `null` distribution on a `backings[*]` entry means
  that backing has never run in this process, which is not the same as "it cost nothing".
- **`coalesced` counts the tickets that rode a batch they did not open.** A large `submissions`
  with `coalesced: 0` is a process with no concurrency — expected on a single interactive user,
  and *not* evidence the seam is broken.
- **`last_decline` + `last_decline_age_s` is why a backing failed**, without a log search. It is the
  difference between "the worker will not start" and "the endpoint answered 503", which need opposite
  repairs. ⛔ **There is no silent fallback**: a declining backing leaves the dense leg off and the
  read declares itself (#2952). If you see `backing: "worker"` next to a live `last_decline`, you are
  on keyword-only reads — roll back or repair; do not wait for it to self-heal.
- **`encode_ms` per backing is the number the decision rests on.** It is measured around the encode
  only — not the queue, not `tolist`, and **not the boot**: a worker's first request pays the cold
  import plus the model load, which is start-up, not encode, and charging it here made the first
  reading after every switch incomparable (and, with nearest-rank percentiles, the published p95
  while `n < 20`). Compare `encode_ms` across backings; compare `collect_ms` for the window.

⛔ **`injected: true` means a TEST installed a backing.** It never appears in production; if it does,
the process is not running the configured encoder and nothing above can be trusted.

#### The cold window — the first query after a worker boot waits, it does not decline

A `worker` backing publishes readiness by CREATING its socket only once its encoder is loaded
(`embed_worker._preload_encoder`), which is why `last_decline` no longer fires on the first request
after a boot. The cost is moved, not removed: a worker's first boot pays the cold import **plus** the
model load before any request is served, and the client waits for it under its own budget —
`TORTOISE_EMBED_WORKER_STARTUP_S` (default **600 s**: the 156.5 s cold import measured in `#13674`
plus `EmbeddingModel`'s own 300 s load bound). That is deliberately NOT
`TORTOISE_EMBED_QUERY_TIMEOUT_S`: the request budget (30 s) bounds a warm round trip and can never
cover a boot, and using it for both was exactly what made the first query decline on a healthy worker.

So:

- **A slow first query on a freshly-started worker is expected, and is not a decline.** The
  ticket's own delivery bound (how long `submit` waits for a batch to FIRE) is sized the same way:
  `window + start-up budget + 1 s` while a boot is in flight, `window + request budget + 1 s`
  otherwise. Sizing it from the request budget alone is what made the first query decline at ~31 s
  of a boot that may legitimately take 600 s — the lever was split in one layer and re-conflated in
  the layer the caller actually blocks in. Confirm a slow query is the boot by the absence of
  `last_decline` and by `backing_state` naming a live worker pid; if boot cost grows past the
  start-up budget the read DECLINES (bounded, never parked) and the remedy is to raise the lever,
  not to repair the worker. A ticket that waits out its whole bound DOES record `last_decline`
  ("no batch fired for this query within …"), so a wedged collector can no longer read as a boot.
- ⚠️ **THAT SAME BOUND GOVERNS THE READ LANE TOO — the cold window's whole consequence.**
  `encode_query` reaches the encoder through `collector.submit`, so a read waits out the boot under
  the SAME `window + start-up budget + 1 s` (~601 s at the shipped defaults), not the 30 s request
  budget. The control plane serves reads from `CONTROL_PLANE_READ_WORKERS` = **8** threads
  (`tortoise/monitoring.py`), so **up to 8 read threads can each park for ~601 s** in the window
  after a deploy or a lever flip, for as long as `embed_seam.backing_booting()` is true. This is the
  same bounded-not-parked trade the record-truth writes make (above), stated for reads because it is
  the one an operator would look for here and not find. ⛔ Read it before calling a post-deploy read
  hang: a live worker pid in `backing_state` with NO `last_decline` is a boot still landing, while a
  `last_decline` of `"no batch fired …"` is a wedged collector — the two have opposite remedies.
- **A `last_decline` on a worker that has been up for minutes is a real fault** — the preload
  finished or it never started, so a decline now is the encoder refusing, not loading. That is when
  the "roll back or repair" instruction below applies.
- **`backing: "worker"` beside a decline STILL means keyword-only reads** — the no-silent-fallback
  rule is unchanged; the difference is only WHEN a healthy boot can produce one (never, now).

#### One encode at a time — a stated ceiling, not a hidden one

The collector is a single thread, so concurrent queries are **serialised** behind the queue rather than
running on N read-lane workers in parallel. That is the intended change: the encoder is pinned to ONE
intra-op thread (`#10296`), so N concurrent encodes on a shared box buy N× contention rather than N×
throughput — and the 2-4 s `embed_encode` this seam exists for *is* that contention, on the same cores
the event loop needs. The 0.36 s/item figure was measured on a single batched encode and is only
reachable in this shape.

It is still a real ceiling. If a future measurement shows a wide, otherwise-idle box losing wall time
to the serialisation, the change is N collectors batching per collector — **gated on that
measurement**, not made speculatively. Until then, read `latency.batches` growing while
`latency.encode_ms.p50` stays flat as "the queue is the limit, not the encoder".

### 4.1.1f Why the box could not answer — `capacity` (#13722)

**Symptom this exists for.** `db.latency_ms` went **3 → 241 → 319 ms** on
`api.premiselabs.co` and every store-touching call breached its bound. The issue
that tracked it could not decide its own first question — *connection pool,
instance saturation, or the 2026-11-17 migration?* — because **no surface
published any CPU evidence about the serving process**. The re-measurement of
2026-12-04 sharpened it: the inflation was present on a route that touches **no
store at all** (`/health` itself, 1.13 s against a 116-121 ms healthy floor), so
most of the cost was already there before any store call, and nothing on the
box could name that. This block is the naming.

```json
"capacity": {
  "sampled_age_s": 4.2, "window_s": 10.0,
  "cpu_count": 4, "effective_cpus": 4, "quota_cpus": null,
  "load": {"one": 6.1, "five": 5.4, "fifteen": 4.9, "per_cpu": 1.525},
  "throttle": {"periods": 1204, "throttled_periods": 331, "throttled_usec": 91827364,
               "window_periods": 100, "window_throttled": 31, "window_share": 0.31},
  "steal": {"cumulative_pct": 0.0, "window_pct": 0.0},
  "pressure": {"cpu_some_avg10": 42.0, "cpu_some_avg60": 31.0, "cpu_full_avg10": 5.0,
               "io_some_avg10": 1.0, "io_full_avg10": 0.0, "memory_full_avg10": null},
  "reasons": ["cgroup-throttled", "cpu-pressure", "load-above-cpus"],
  "error": null}
```

**Read it in this order** — each figure measures a different mechanism, so none
substitutes for another:

| field | what it decides |
|---|---|
| `throttle.window_share` | Fraction of CFS periods in the window in which this cgroup had **exhausted its CPU quota** and the kernel forced it off-CPU. Non-zero is the kernel taking the CPU away — not an inference from latency. This is the figure that settles "instance saturation" (issue indicator 1). |
| `steal.window_pct` | CPU time the hypervisor gave to a co-tenant, from `/proc/stat`'s `steal` column. A different mechanism from throttling (quota vs. neighbour); a guest that is throttled reads 0 here and vice versa. |
| `pressure.cpu_*` | PSI: the kernel's own "% of wall time some/all tasks were stalled waiting for CPU". The only figure that measures **demand** rather than supply, so it moves first when work is queued. `io_*` is the same question for disk (the loop-block "filesystem wait" class). |
| `load.per_cpu` | 1/5/15-minute load divided by `effective_cpus` — **not** by `cpu_count`. `getloadavg()` is host-wide and `os.cpu_count()` is the host's count, so a quota-limited box would read "quiet" on the naive ratio. `effective_cpus` is affinity- and quota-aware (a fractional quota is FLOORED, so the ratio overstates contention, the safe direction). |
| `quota_cpus` | The cgroup v2 `cpu.max` in force, walked from this cgroup **and every ancestor** (a `CPUQuota=` slice usually sets it above the process's own cgroup). `null` means unlimited OR unreadable — see `effective_cpus` for what the process is actually held to. |
| `reasons` | The conditions TRUE in this sample, from a closed set: `cgroup-throttled` (window share ≥ 5%), `cpu-steal` (≥ 5% of jiffies), `cpu-pressure` (PSI `some avg10` ≥ 20%), `load-above-cpus` (≥ 1.0 per effective CPU). |

```bash
curl -sS https://api.premiselabs.co/health | jq '{db: .db.latency_ms, cap: .capacity}'
```

**Diagnose with the pair, never the block alone.** A slow window whose
`capacity.reasons` names `cgroup-throttled`/`cpu-pressure` is a **starved box**:
no route-level optimisation touches it, and the remedy is capacity (`fly scale`,
which is a MANUAL operation — see `fly.toml`'s `cpus` note). A slow window with
`reasons: []`, `window_share: 0.0`, flat `load` and a quiet `pressure` is a
**store or route** problem, and the capacity half is exonerated by measurement
rather than by argument.

⛔ **What this block is NOT (each a decision, not an omission):**

- **It never feeds `status`.** A box under CPU pressure is still UP; folding it
  in would make Fly restart a healthy process forever (#10185/#10620). Same rule
  as `capture`, `record`'s counters and `wait_bound_breaches`.
- **`reasons` is evidence naming, not a verdict.** It does not conclude that the
  store is slow — it names CPU-side conditions that were true, so a reader
  correlating them with `db.latency_ms` can tell a starved box from a slow store.
- **Every windowed figure is a DELTA between two refresher samples**, on the
  `RECORD_REFUSAL_WINDOW_SECONDS` principle: the raw counters are cumulative
  since container start, so a single throttle twenty minutes ago would otherwise
  read as "starved now" for the life of the process. On the first sample — and
  on any host where the counters are not published — the figure is `null`,
  never `0`: "no reading" and "measured, and clean" are different facts.
- **`/health` never samples it.** The refresher (`_health_probe_loop`) reads the
  host off the request path; the handler reads the cached block (#2850 — a
  liveness surface that did its own I/O would stall exactly when it is needed).
  `sampled_age_s` is how stale the read is; it tracks the probe interval
  (`TORTOISE_HEALTH_PROBE_INTERVAL`, 10 s default).
- **cgroup v2 only.** A v1 host publishes `null` for `quota_cpus` and for the
  throttle figures rather than guessing from differently-shaped files; its
  `load`, `steal` and PSI (where present) are unaffected.

### 4.2 Billing mirror drift — verify and repair an under-delivered plan (#8878)

**Symptom.** A customer pays for a higher tier and is enforced at a lower one.
Their writes fail with `Team points limit reached (…) — Upgrade your plan`
(`-32006` / HTTP 402 `quota_exceeded`) while reads keep working — so the
instrument that reports health still answers and only the writer fails. Their
`GET /v1/team` shows the LOW tier with `subscription_status: "active"`.

**Mechanism, stated so it is not re-diagnosed.** The stored `tier` on the org
row IS the entitlement (`billing.effective_tier` never derives upward), and its
ONLY writer is the Stripe webhook. One missed or failed
`customer.subscription.*` delivery therefore capped the org permanently.
`billing.reconcile_org` repairs one org but had no production caller until
issue #8878, so nothing ever compared the store against Stripe.

**Do NOT diagnose this from `/v1/team`'s `checkout_price_id`.** That field is
the CATALOG's default CTA price (`_default_checkout_price_id()` → pro monthly
for every org) plus the tier→price map — it describes the upgrade buttons, not
what the org pays. The only server-side evidence of the price is the org's
`subscription_id` / `stripe_customer_id` in Stripe.

**Repair the FLEET now** (internal key required). There is no per-org route:
this reconciles **every** billed org, and a run already in flight answers `202
{"status": "already_running"}` having done nothing — **unless** that run has
held the lock past the staleness bound, in which case it is presumed wedged and
answers `503 {"status": "reconcile_stuck"}` instead. 202 is a benign overlap
(the next scheduled run retries); `reconcile_stuck` is **not retryable** — wait
for the pass to end or restart the process.

```bash
# --max-time is required, not decoration: /v1/internal/ is prefix-exempt from
# the 10s transport-wait bound (hosted_api.py, the exemption's own comment), so
# without it this hangs with nothing printed — in exactly the situation you run
# it. `--fail-with-body` (NOT bare `-f`) turns a 4xx/5xx into a non-zero exit
# while STILL printing the body: this route answers TWO named 503s with
# opposite remedies (`reconcile_stuck` = wait/restart; `enumeration_incomplete`
# = read `reason`), and `-f` prints no body at all, so the operator's very first
# 503 would not say which one they have. The bound sizes the pass
# (N orgs x a Stripe round-trip).
curl -sS --fail-with-body --max-time 600 -X POST "$INTERNAL_API_URL/v1/internal/billing/reconcile" \
  -H "Authorization: Bearer $FASTAPI_INTERNAL_KEY" | jq .
```

**Repair ONE org** — for the org in the ticket, call the per-org function
instead (the route cannot target a single org):

```bash
# Supabase/control-plane mode: sdk may be None (the org row is authoritative).
python -c 'from tortoise.billing import reconcile_org; import sys; print(reconcile_org(None, sys.argv[1]))' "$ORG_ID"
```

**Which subscription the pass mirrors when the org holds more than one** (the
rule that decides between them, so it is not re-diagnosed as a bug): the stored
`subscription_id` is authoritative for **identity**, never for the current
entitlement. An INACTIVE one, and one that is `cancel_at_period_end`, is a
pointer to **check against the customer**, not to trust — mirroring a stale
pointer on sight is the #8895 P1. The customer's subscriptions then decide, in
this order: a live (`active`/`trialing`) one beats a merely-`past_due` one; and
within the live ones a newer, not-ending subscription replaces an ENDING one
**only when it is ranked at or above it** on the same node-cap ladder the drift
row reports. A subscription with `cancel_at_period_end` is still **in force** —
the customer has paid it through `current_period_end`, and cancelling is not a
refund — so an org that adds a cheaper subscription inside that window keeps
the higher tier until the period ends, and only then drops. When a
still-in-force cap **cannot be read** (a price rotated out of
`STRIPE_PRICE_IDS`, a ladder missing a required limit key) that sub is kept for
the same reason — and because a subscription that cannot be RANKED cannot be
mirrored in either shape named here (both raise before any write), the org
lands in `failed` with its stored tier untouched and the run reds: loud, never
a silent downgrade. That covers an unrankable sibling in the same ending set
too, which is why a red run can appear for an org whose new subscription would
not even have been a downgrade.

**A red run naming a price id or `pricing.json`: fix the CATALOG, never the
tier.** `STRIPE_PRICE_IDS` holds exactly one id per (tier, interval), so putting
a retired id back **overwrites** the id that slot holds now: the orgs sitting on
the displaced id then red in their turn, and — if the id is the MONTHLY one —
that plan's Upgrade CTA starts offering the retired price. Before touching the
slot, list the subscriptions currently on that id in Stripe (filter by the
price): restore the id only when nothing is on it. If something is, do not swap
— moving a live subscription's price is a money-moving, prorating action on an
org that has already paid through `current_period_end`, so it needs the billing
owner, not the runbook. A `failed` row whose error names `pricing.json` (a
missing limit key) has the same remedy as `direction: null`: fix the ladder.

Note that a cap which is present but `null` means **UNLIMITED**, not "unreadable"
(#8946): `tier_limits` returns it as-is, and since that fix the reconciler ranks
it ABOVE every finite cap — so an org on such a tier claims `paid`, and a repair
from it to a finite tier records `direction: "down"`. One shape is degenerate and
reported as such: a ladder that declares the **Free** tier itself `null` —
nothing can outrank unlimited Free, so a tier sitting at Free's cap (Free itself,
a `NULL`/unrecognised stored tier) claims `unpaid` and is counted `skipped`,
while a NAMED tier with a FINITE cap on that same ladder claims nothing provable
and is counted `unverified` as a config fault (a `pricing.json` whose paid tiers
sit below an unlimited Free contradicts itself). What that changes for an
operator is the **attribution**, not the count: a `"paid"` claim from a readable
ladder and the `"unknown"` claim from a read failure share the `unverified`
bucket and the `::warning::` it drives, so an org on an unlimited **named** tier
(with Free FINITE — the degenerate free-unlimited ladder above is the exception:
there it claims `unpaid` and is counted `skipped` and warns nothing) with no
verifiable subscription is still counted `unverified` and still warns — only the
log line changes: for the `"paid"` claim it no longer names a cause the code
never established ("the pricing ladder could not be read") for a ladder that was
in fact read and said unlimited. The bucket is the honest one either
way: `unverified` is the only bucket that keeps a stored-*paid* org out of
`skipped`. Note also that a
`direction: "down"` row can be a REAL reduction of entitlement that the ladder
itself made — check `from_max_nodes` is `null` before reading it as a billing
mistake; when BOTH of `from_max_nodes` / `to_max_nodes` are `null` the enforced
cap did not move at all (two unlimited tiers), and only `"up"` ever pages. The
earlier caveat — that such a cap "ranks as unreadable" and
could record `a repaired tier change nobody proved` (#8943) — no longer applies
to a `null` cap; it applies to a ladder that cannot be READ, which is the
`direction: null` case below. And
in the **Actions** log `failed[].org_id` is a stable fingerprint (`org-…`), not
the real id — the JSON payload carries the real one; re-fetch it with the curl
at the top of this section unchanged (it carries `--max-time 600` and
`--fail-with-body`), remembering that a fresh POST starts a NEW pass, so expect
`202 already_running` / `503 reconcile_stuck` as documented. The same `failed`
row appears when this arm **withholds an upgrade**: the newer subscription is
pricier in Stripe, but the pass cannot see that — with the kept sub unreadable
the comparison never runs. When instead only the **newer** sub's cap cannot be
read, the still-in-force one is mirrored normally: the row is `unchanged` when
the store already held that tier (the usual case) and an ordinary `repaired`
when it had drifted — an UP drift still pages and reds as always. That
candidate is not applied and nothing is logged about it, and it does not
self-heal: when it later becomes the only live subscription the pass reds for
it until the catalog is fixed. All of this is the **cadence's** guarantee, not
the system's, and the `customer.subscription.updated` webhook can defeat it
BEFORE the next pass: the handler applies provider truth for the subscription
its event names — a new, cheaper one included, and the stored pointer too —
at any time. Nothing in the cadence undoes that: the rewritten pointer reads as
current, so the next pass mirrors the cheaper subscription and reports
`unchanged` and the ending one is never listed. Restoring the tier needs an
operator (a per-org reconcile with the pointer back) or a later event; the
missing rank guard on that path is #8942. A **genuine** cancellation still
downgrades the moment Stripe says so: with no live subscription at the customer
there is nothing to prefer and the stored one is mirrored. A customer lookup
that **fails** is neither — the org is left alone and counted `unverified`
(paid tier) or `skipped` (unpaid).

A pass returns `checked` / `repaired` / `unchanged` / `unverified` / `skipped` /
`alerted` / `failed` / `unrepaired` and one `drift` row per repaired org, each
carrying `from_tier` / `to_tier`, `from_max_nodes` / `to_max_nodes` (the
enforced node cap before and after — the number that actually refused the
customer's writes) and a `direction`:

- `direction: "up"` — a paying org WAS being under-delivered. The reconciler
  pages it through the billing notify channel (Resend + Telegram), and the
  daily driver also fails its run. Counted in `alerted`.
- `direction: "down"` — Stripe truth (a portal downgrade/cancellation) reached
  the mirror late. Reported, never paged.
- `direction: null` — the before/after pair could not be ranked because the
  pricing ladder could not be READ (`tier_limits` raised — a malformed or
  incomplete `product/pricing.json`, #750.8). That is a **config fault, not a
  no-op**: an unrecognised tier is NOT this case, it resolves to Free's cap and
  ranks normally, and neither is a `null` cap — that means unlimited and
  ranks ABOVE every finite cap (#8946). ONE unreadable side is enough (#8946):
  the raise is per tier, so an unreadable tier against a readable one used to
  be ranked against `None` and could page a false `up`. Never paged;
  investigate the pricing file.
- `unverified` — no active subscription could be established for an org whose
  stored tier claims PAID entitlement, **or whose claim could not be decided at
  all**. Four causes land here and the counter does not distinguish them:
  Stripe answered and named no active subscription; the customer lookup itself
  failed (a provider error is not a verdict, so the org is left alone); the
  pricing ladder could not be READ (#750.8); or the ladder IS readable and
  contradicts itself (Free declared unlimited while the org's tier publishes a
  finite cap — see the `null` cap note above). Any of them makes "is this tier
  paid?" UNKNOWN rather than "no" — neither an unread nor a self-contradicting
  file is evidence that a stored `pro` org pays nothing — so the org is counted
  here instead of `skipped`. The counter does not decide the cause, and the
  Actions warning cannot either. The DISCRIMINATOR IS THE PER-ORG SERVER LOG
  LINE, which names the ladder's own cause ("the pricing ladder could not be
  read" vs "the pricing ladder contradicts itself") beside the
  subscription-side ones ("the customer lookup failed" / "(Stripe named none, or
  the customer lookup failed)").
  Two shapes, and only ONE of them reaches a RED run:
  - orgs whose repair path reads the ladder raise inside
    `mirror_subscription` (`KeyError: pricing.json tier … missing required
    limit keys`, or `JSONDecodeError` / `FileNotFoundError` /
    `AttributeError` for a malformed, missing, or wrongly-shaped file), land
    in `failed`, and redden the run with rows naming the error — so a broken
    pricing file is NOT a silent no-op;
  - orgs with no resolvable ACTIVE subscription take the `noop` arm, land in
    `unverified`, and never fail the run — that much is true of all four
    causes, which is why `unverified` alone is ambiguous: ladder (unread or
    self-contradicting), fleet-wide customer-LIST failure, or a Stripe key
    pointed at the wrong account.

  A fleet of only the second kind shows a jump in `unverified`, no `failed`
  rows, and exit 0 — read the per-org line before touching
  `product/pricing.json`. All four mean "nothing was verified", never a mass
  cancellation.
  Nothing was verified against a subscription, so this is NOT `unchanged` —
  and it is deliberately not auto-downgraded either. Counted and logged
  loudly; a non-zero number is a person to look at.
- `skipped` — nothing to reconcile: no `subscription_id` / `stripe_customer_id`
  at all, **or** a Stripe customer binding whose stored `tier` is at or below
  Free's cap — there is no entitlement to verify. The usual cause is an
  abandoned checkout (every abandoned checkout leaves a binding — `hosted_api`
  persists `stripe_customer_id` before the checkout session), but it is not the
  only one: an unpaid-tier org whose active subscription could not be checked at
  all (the customer lookup failed) also lands here. Routine in that nothing is
  written and nothing is owed — but only because leaving it alone is free, not
  because Stripe was heard from.
- `unrepaired` — Stripe resolved a tier the store did NOT end up holding. That
  is a broken repair, not a clean pass; treat it as an incident.
- `checked` / `repaired` / `unchanged` / `failed` — as named: orgs with a
  billing identity this pass attempted, orgs whose stored tier moved, orgs that
  already matched Stripe, and orgs that raised (Stripe outage, unknown price,
  a control-plane write that matched no row).

**Cadence.** `.github/workflows/billing-reconcile-cron.yml` runs the pass daily
(04:43 UTC) with `INTERNAL_API_URL` + `FASTAPI_INTERNAL_KEY`, and the run FAILS
**and pages Telegram** when the request fails (including the driver's own 600 s
`-m` ceiling — `/v1/internal/` is prefix-exempt from the transport bound and has
no server-side one, so the caller publishes its patience), when the endpoint
answers `503 enumeration_incomplete` (the pass could not certify the WHOLE
fleet, so it compared an unknown fraction and refuses to report that as clean),
when it answers `503 reconcile_stuck` (a previous pass has held the reconcile
lock past its staleness bound and is presumed wedged — the fleet is NOT being
reconciled and retrying will not help; the lock clears when that pass ends or
the process restarts), when the response cannot be read as a summary, when any
org `failed` to reconcile, when any org is `unrepaired`, or when any `drift` row
went `up`. The `enumeration_incomplete` body carries a `reason` naming which leg
refused (a partial page, a lower-bound page, or a missing enumeration seam) —
the lower-bound and missing-seam legs are structural, so retrying does not
repair them, while a partial page is usually a row inserted or deleted MID-WALK
and certifies on the next run, so retry that leg once before treating it as
structural; the
`reconcile_stuck` body carries `status` + `detail` and NO `reason`. A control
plane OUTAGE is a different path: `query_all` raises a bare `RuntimeError` the
endpoint does not catch, so it arrives as an unnamed 500 with no reason at all.
The page leg sources `.github/scripts/telegram-send.sh`, so the job starts with
`actions/checkout` — a hosted runner's workspace is empty otherwise, and the
source would fail before `tg_send` ran (a page step that can never deliver).

**`202 already_running` is a no-op, and whether it is a failure depends on the
trigger.** The endpoint answers it for a CONCURRENT pass (`nothing queues`, the
next scheduled run retries). A **scheduled** run that lands inside an operator's
manual pass therefore exits 0 with a notice — the manual pass is covering the
fleet — while a **`workflow_dispatch`** that did no work FAILS, because a
dispatched run that silently did nothing must not look like a completed pass.
So if you dispatch right after the 04:43 UTC schedule and it reds with
`already_running`, that is the driver telling you to re-dispatch; it is not an
incident.
The driver is external deliberately (same reasoning as the backup sweep, #596):
an in-process timer dies with the process and is invisible when the app is
crash-looping — exactly when a missed delivery is most likely.

⚠️ **Known residual — a driver that never runs is silent.** This covers the
app-down leg only. If GitHub stops running the schedule (it disables schedules
after ~60 days of repo inactivity — "a missing run looks like silence", §7.8),
no request is made, so nothing fails and nothing pages; nothing watches for a
MISSING pass. The backup driver (#596) covers that leg with a run stamp plus an
out-of-band staleness check, and this one does not yet.

### 4.3 Which build is serving — the `build` block on `/health` (#10447)

**Symptom this answers.** "Is this deployed?" — asked of an endpoint that
published `status`, `db`, `probe`, `loop_stale_ms`, `backup_watcher`,
`change_feed` and `record` and named **no build**. A STALE build serves every
one of those happily, so `status: ok` was true and uninformative at the same
time. `/health` now carries one additive block, `build` (unauthenticated, like
the rest of the payload, so no shell and no key are needed):

```bash
curl -s https://tortoise-y4mjjq.fly.dev/health | python3 -m json.tool | sed -n '/"build"/,/}/p'
```

| field | what it tells you |
|---|---|
| `version` | `tortoise.__version__` — the package version, mirrors `pyproject.toml`. Same value `/v1/version` publishes, from the same resolver |
| `commit_sha` | the commit the **deploy** was told to build (`TORTOISE_GIT_SHA`, stamped by `deploy-hosted.yml` from `GITHUB_SHA`) — never a hand-edited constant. `null` = nothing stamped it (selfhost / local dev / a stripped deploy), which is an absence that says so, not a value that looks current. Identical to `/v1/version`'s `commit_sha`; the two surfaces cannot disagree |
| `commit_dirty` | `true` / `false` / **`null`**. `true` = the image was built from a working tree that DIFFERED from `commit_sha` (the deploy stamps `TORTOISE_GIT_DIRTY` from `git status --porcelain` over the same tree `flyctl deploy` uploads as its build context, declared `workflow` in `.github/scripts/fly-managed-secrets.txt`). `false` is a positive claim — staged only when the tree is provably clean, meaning **no tracked modification and no untracked non-ignored file** (⚠️ narrower than "the image equals the commit": the build context is filtered by `.dockerignore`, not `.gitignore`, so a *gitignored* artefact under a `COPY`'d path is not seen — no step in the deploy job creates one, so it is a declared residual). ⚠️ `null` means **NOT STATED** (selfhost / local dev, or an image built before #10447's reopen): read it as "clean" and you have read a fact nobody published. `tortoise/env_truthy.py` is the vocabulary: `1`/`true`/`yes`/`on` → `true`, `0`/`false`/`no`/`off` → `false`, anything else (including unset and blank) → `null`, never `false` |
| `build_identified` | `true` only for a well-formed 7-40 lowercase-hex `commit_sha` **with an explicitly clean tree stamp** (`commit_dirty: false`). `false` is the "cannot check" refusal — an unstamped deployment, `unknown`, `main`, a literally unexpanded `${GITHUB_SHA}`, a dirty tree, or a tree whose dirtiness was never stated. Key a staleness probe on THIS, not on `commit_sha != null` |
| `build_identified_reason` | WHY `build_identified` is `false` — `null` when it is `true`, otherwise one of `no_commit_stamp` (nothing deployed a sha: selfhost/local dev), `commit_stamp_not_a_sha` (a stamp that cannot be compared to `origin/main`), `tree_dirty` (real dirty build), `tree_dirt_unstated` (the deploy never said). Four different worlds, four answers: without this a reader has to guess whether "false" means "we do not know" or "we know it is not clean" |
| `image` | the image (build artefact) this process was **started from** — Fly injects `FLY_IMAGE_REF` into every Machine, so the runtime names the artefact that created it (`registry.fly.io/tortoise-y4mjjq:deployment-…`). `TORTOISE_IMAGE_REF` is the non-Fly spelling and is read first. ⛔ It is the **artefact**, not the commit: `commit_sha` says which commit was built, `image` says which build is running — for a source-built deploy they correspond, but only this field names the thing that would be rolled back. `null` = nothing stated one (a local run), never a placeholder |
| `started_at` | ISO-8601 UTC timestamp of process start — restart-loop detection (a value that keeps moving means the machine is being recycled, cf. §6) |
| `migrations_head` | the highest numeric-prefixed `supabase/migrations/*.sql` file **this IMAGE CARRIES**, ordered numerically (`999_b` < `1000_a`), so a stray `seed.sql` cannot publish itself as the head. ⛔ **It is NOT "which migration has been APPLIED to the database".** This process applies no schema migrations (`entrypoint.sh` has no migration step; `supabase-deploy.yml` applies them) and the deploy gate classes index-only drift as WARN (exit 0, `.github/scripts/check-migration-drift:25-26`), so the image can carry a migration prod has not applied. The applied set is a database fact — read `supabase_migrations.schema_migrations`, not this endpoint. `null` has **two** causes and `migrations_source` names which: no migration-shaped file was found in the image (`null`), or the resolver RAISED (`error` — the image may carry everything and the reading is broken) |
| `migrations_source` | which population `migrations_head` was read from: `checkout` = the schema tree was chosen (what the deployed image COPYs) or `package` = only the record lineage a wheel ships. The packaged answer is plausible and wrong for the inventory question, and without this field the two are indistinguishable. `error` = the resolver raised, so the head above is a failed reading and **not** an empty image. `null` = the two paths could not be compared. ⚠️ `checkout` means *the checkout tree was selected*, not *all 77 files were present in it* — neither answers "were they applied" |

⚠️ **`build` deliberately does NOT fold into `status`.** A stale deploy is UP;
degrading `status` over it would make Fly restart a healthy process forever
(the #2850 restart-loop shape). Currency is a **COMPARISON the reader makes** —
`check-deploy-staleness.sh` compares `commit_sha` against `origin/main` with
`git merge-base --is-ancestor`. So `status: ok` on `/health` means "this process
is liveness-healthy", **never** "this is the build I expected"; §4.1's client
contract is unchanged and `deploy-health-gate.sh` still reads `db.ok` by value.

⛔ **The operator misread this section exists to prevent:** `build_identified: false` with `build_identified_reason: tree_dirt_unstated` is **unstamped**, not clean; and `commit_dirty: null` on any deployment still answers nothing about the tree. Read `commit_sha` against the expected commit, then read `commit_dirty` only as far as it goes (`null` ≠ clean).

### 4.4 The consent bridge's two key homes — the `consent_token_key` block (#10488)

**Symptom this answers.** *"Consent approvals expire instantly and the AS says `invalid_token … signature does
not verify`."* `CONSENT_TOKEN_SECRET` has **two homes** — the Fly/AS copy, staged by CI from the GitHub repo
secret, and the Cloudflare Pages copy a human types into the dashboard — and on 2026-11-01 they held
different values. The mint answered `200` with a well-formed JWT, the verifier answered `401`, every deploy
was green, and the only user-visible symptom was the consent page telling the visitor *"Your approval expired
before it was issued"*, i.e. blaming their session. The full contract is
`docs/engineering/auth/consent-identity-bridge.md` §2.5; this section is the reader-facing table.

Each half publishes a **truncated hash** of the key it holds — `sha256(key)[:12]`, 12 lowercase hex, never the
key and never a prefix of it — and one comparison settles whether the two agree:

```bash
uv run python tools/consent_key_check.py           # AGREE 0 · MISMATCH 1 · SPLIT 1 · OFF 2 · UNVERIFIABLE 2
curl -s https://api.premiselabs.co/health | python3 -m json.tool | sed -n '/"consent_token_key"/,/}/p'
```

| field | what it tells you |
|---|---|
| `key_fingerprint` | `sha256(key)[:12]` of the key **this half holds** — 12 lowercase hex, or `null` when it holds none. Both halves publish it, so two equal strings are the only evidence of agreement. Reproduce it yourself: `printf %s "$CONSENT_TOKEN_SECRET" \| sha256sum \| cut -c1-12` |
| `configured` | `true` / `false` / **`null`**. `false` = no usable key. ⛔ `null` = **the half could not tell you** (its resolver could not run) — never read it as `false`: "did not say" and "has no key" are different readings, and only the second may be compared against the other half's silence |
| `reason` | a **CLOSED SET** of codes, never a message: `not_set` (absent/empty), `padded` (survived with surrounding whitespace), `reused_credential` (equals another credential this deployment holds — §2.3 bans it), `too_short` (under the 32-byte floor), `not_utf8`, `unreadable` (paired with `configured: null`). The Pages half publishes only `not_set`. ⛔ An **unknown** code is `UNVERIFIABLE`, not new information — the checker refuses anything outside the set so a value is never echoed into a log or an issue body |

⚠️ **`consent_token_key` deliberately does NOT fold into `status`** — same reasoning as `build` above: a split
key is a deployment-identity problem, not a liveness problem, and degrading `status` over it would make Fly
restart a healthy process. Its consumer is `.github/workflows/consent-key-drift.yml` (every 30 minutes,
auto-files one issue per streak); to silence it use `gh workflow disable consent-key-drift` — **no PR and no
file edit**, because a `schedule` only fires from the default branch.

⛔ **The operator misread this section exists to prevent — two of them.** (1) **`MISMATCH` during a rotation
is the rotation.** Pages bakes env at deploy time, so between "set the value" and "redeploy Pages" the check
reads `MISMATCH` by construction; finish the redeploy rather than rotating again. (2) **`fly secrets set`
alone is not a rotation.** `.github/scripts/fly-managed-secrets.txt` declares
`CONSENT_TOKEN_SECRET gh-secret:CONSENT_TOKEN_SECRET`, so every `deploy-hosted` run re-stages the GitHub
value and silently reverts a hand-set Fly value — after you had seen `AGREE`. Rotate the **repo secret**
first, then the Pages value, then redeploy Pages.

⚠️ **A `[ledger]` warning on a GREEN reading is not a red.** When the run reads `RC: 0` / `AGREE` it
resolves all three ledger titles, and a failure to do so **warns instead of failing the run**
(#13192). Read the captured `[ledger]` lines for the reason — and read the RIGHT one: the line that
names a **ledger RESOLVE** failure (`ledger search failed …`, `it stays OPEN`, `answered
state='…'`, `was CLOSED but the resolution comment failed …`) says WHICH failure occurred, and the
`::warning::` beside it only states the consequence (all three possible outcomes at once, because
`af_resolve`'s exit code does not carry which one).
⛔ On the SEARCH-failure path only, a SECOND `[ledger]` line comes before it — `issue search failed …
this failing run IS the alert` — which is the substrate's FILING rationale
(`auto-file-issue.sh:156`), re-emitted verbatim; on a green reading nothing was being filed and this
run is NOT the alert. ⛔ Its ABSENCE on the other paths means nothing: a refused close and a failed
resolution comment each emit their own single line and no filing line at all. ⛔ And when the resolve
could not even get a temp file there is **no `[ledger]` line at all**: the warning is
self-describing (`could not create a temp file …`) and that is the whole signal. What an operator
must DO differs by which half failed:

| what the warning describes | the ledger is left | what to do |
|---|---|---|
| the ledger could not be READ (no token, `gh`/`jq` missing, the issue search answered an error or something unparseable) | **OPEN**, and nothing was claimed resolved | a **transient** search error: nothing — no re-run is needed, the next green tick that can see the ledger closes it. ⛔ If the reason is a **missing token or `gh`/`jq`**, fix that first: no tick can ever close it until you do. Do not close it by hand either way: that asserts a resolution nobody observed |
| the close write was **REFUSED** by the API | **OPEN** (`it stays OPEN`) | the next green tick retries — ⛔ **unless the refusal is a permissions one.** A token without `issues: write` leaves this detector deaf while it looks green (#2140), and `af_close_issue` discards the PATCH's stderr, so a 403 is indistinguishable from a transient 5xx in the log. If the refusal repeats, check the token's scopes instead of waiting |
| the close's **RESPONSE did not confirm it** (`state != closed`) | **UNVERIFIED** — the PATCH may have landed | ⛔ **check the issue itself.** If it is closed, no later tick will ever write the resolution note (a later run sees no open match and reports "nothing to resolve"), so add the `Resolved` note by hand |
| the **resolution comment could not be POSTED** (after the close landed) | **CLOSED**, and the **record IS missing** | ⛔ add the `Resolved` note by hand; waiting will not produce it |
| the note posted but its **author could not be verified** (`af_actor_ok`: the write's response carried no `user.login`, or carried the wrong one) | **CLOSED**, the note **EXISTS** — only its author is unverified | nothing to add (do not post a second note); at most check that the note is the one you expect. ⛔ This is the **#2706 write-author trap**, and it is the same trap on the resolve path as on the filing path — `auto-file-issue.sh:321-322`: *"the resolution comment's author is asserted from the write's own response, so the PAT trap fails loudly here too"*. The dedupe search's `author:` qualifier is **not** a guard against it: that qualifier filters the *ledger issue's* author, i.e. who filed the open issue on an earlier run (`auto-file-issue.sh:147`), not which credential is resolving now. In **this** workflow it cannot happen only because `consent-key-drift.yml:176` pins `GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}`; any adopter of `af_resolve` that resolves with a PAT hits it |

⛔ The check colour is green on that arm either way, so **the warning is the only signal** — never
dismiss it just because the run passed. ⛔ The opposite arm is deliberate and is NOT covered by this:
on a `MISMATCH` / `SPLIT` / `UNVERIFIABLE` reading a `file` that cannot search **fails the run**, and
there the failing run IS the alert (never dismiss that red).

## 4.5 Local Development — Local Stays Local

**Best practice: a self-hosted/local instance is intentionally local.** Do not
point local tooling at the hosted (cloud) DB — a remote connection from a local
install defeats the purpose of hosting locally.

> **Exception — the committed repo-root `.mcp.json` defaults to the HOSTED
> endpoint.** That file ships pointed at `https://api.premiselabs.co/mcp/` with
> an env-indirect `Bearer ${TORTOISE_API_KEY}` (`tortoise/onboarding/SKILL.md`
> §3b), so an agent launched inside this checkout talks to the hosted API, not
> to a local daemon, unless you point the `tortoise` entry's `url` back at your
> own daemon (`http://localhost:8000/mcp` — the self-host path in
> `docs/quickstart-selfhosted.md`). The local rules below describe that
> self-hosted/stdio configuration.

- Local tooling (MCP server, SDK scripts, graph-scripts) resolves its DB target
  from `TORTOISE_DB_URI` — canonical local form
  `docker://:<generated-password>@localhost:6379/tortoise` for the compose
  stack (`docker-compose.yml` generates the FalkorDB password into the
  `tortoise-secrets` volume on first boot — read it with
  `docker compose exec falkordb cat /secrets/falkordb_password`; a hand-started
  dev container keeps whatever `--requirepass` you gave it). Compose publishes
  127.0.0.1:6379. A **stdio** MCP entry sets its own `env` block; the compose
  daemon resolves `TORTOISE_DB_URI` from its own environment, and the committed
  repo-root `.mcp.json`'s `tortoise` entry carries no `env` at all (see the
  exception above). The legacy `FALKORDB_*` trio defaults to the
  same port (`FALKORDB_PORT=6379` in `.env.example`; code defaults stay
  on the legacy port — env-overridable — for backward compat with older local containers).
- The MCP server loads a repo-root `.env` if present and **fails loud** when the
  URI is unset — it never silently connects to an empty embedded graph.
- `FalkorProjection.from_uri` accepts `docker://`, `redis://`, and `rediss://`.
  The `redis://`/`rediss://` schemes exist for managed/hosted instances; hosted
  production (`FLY_APP_NAME` set) requires `rediss://` — `entrypoint.sh`
  refuses any plaintext `redis://`/`docker://` value — and resolves
  `FALKORDB_CLOUD_URI` → `TORTOISE_DB_URI` at runtime.
  ⚠️ **A shell INSIDE the machine sees `TORTOISE_DB_URI` SET AND EMPTY**
  (#13320 note 2): `fly.toml`'s `[env]` block ships `TORTOISE_DB_URI = ""`, and
  `entrypoint.sh` only *replaces* that value for the process it execs — it tests
  `-n` and `export`s `FALKORDB_CLOUD_URI` into it, so the APP is correct while
  `fly ssh console` (which reads `[env]`, not the entrypoint) hands an operator
  the empty string. An operator script that then does
  `os.environ.setdefault("TORTOISE_DB_URI", uri)` keeps the empty value (the key
  is present, so `setdefault` is a no-op) and dies with
  `RuntimeError: TORTOISE_DB_URI is empty in production`. ASSIGN it instead —
  `os.environ["TORTOISE_DB_URI"] = os.environ["FALKORDB_CLOUD_URI"]` — which is
  what the #13320 reproduction does.
- Restart the MCP server after changing the URI (resolved once at startup).

**Self-hosted authenticated MCP (`serve --http`, #702):** local stdio is
dev-mode only (no auth tokens on stdio — setting `TORTOISE_API_KEY` disables
it). For an authenticated local MCP endpoint, the DURABLE path is the compose
daemon (docker-compose.yml — set `TORTOISE_API_KEY` there, connect to
`http://localhost:8000/mcp`). For a single-agent eval setup without Docker:

```bash
tortoise key create                    # bootstrap a local registry team + tt_ key
TORTOISE_DB_PATH=~/.tortoise/tortoise.db tortoise serve --http   # tenant auth, binds 127.0.0.1:8000
```

> ⚠️ **Embedded FalkorDBLite (TORTOISE_DB_PATH) is SINGLE-WRITER, EVAL ONLY**
> (#942): fine for ONE agent; concurrent writers lose data. The embedded+tenant
> combo above is a single-agent eval setup — NOT a supported team deployment.
> Teams/multi-agent/production use the compose sidecar or managed Cloud.

- Client config: `url http://127.0.0.1:8000/mcp`, header `Authorization: Bearer tt_<key>`.
- HTTP (tenant) mode uses a fresh `org_{id}` namespace — existing stdio data
  stays in the `tortoise` graph (no automatic migration).
- `--auth static` (single `TORTOISE_API_KEY`/`--api-key`) and `--auth none`
  (localhost eval, NO auth) are available; default bind 127.0.0.1.
- Static-auth first run: `export TORTOISE_SECRET_PEPPER=$(openssl rand -hex 32)`
  before `serve --http --auth static` — required when the static key comes
  from the `TORTOISE_API_KEY` env var: the auth import fails on startup in
  that case. Passing `--api-key` directly does not need it.
- Changing `TORTOISE_SECRET_PEPPER` invalidates all local keys (re-run
  `tortoise key create`).

**`--auth none` safety (fail-closed):** `serve --http --auth none` on a
non-loopback/wildcard `--bind` is **refused (exit non-zero)** unless
`--allow-insecure-no-auth` is passed — and that override is **UNSAFE**
(no authentication; trusted networks only). Loopback binds (default
`127.0.0.1`) with `--auth none` remain allowed. For a LAN-accessible server,
pass `--allowed-hosts HOST[,HOST...]` (e.g. `--bind 0.0.0.0 --allowed-hosts
myhost.lan`) so the host guard accepts the hostnames clients use.

Do **not** commit `.env` (gitignored) and do **not** put DB credentials in
`.mcp.json`.

## 4.6 Session Capture — LLM Provider Configuration (#1197)

`POST /v1/sessions` — the beta testers' most-critical feature — runs the LLM
extractor over the conversation. **A capture is stored unconditionally**:
with no LLM provider key configured the Session + its turn Points are STORED
and stay searchable, and only the LLM extraction into memory points is
skipped — the receipt carries `extraction_mode: "no-provider"` plus a warning
(#3892 owner ruling, 2026-09-18), or `extraction_mode: "extraction-disabled"`
when the team turned extraction OFF in the dashboard (#4258, default ON). The regex extraction loop was removed as a
product path (#822) and there is no fallback, so with no key no memory points
are produced. This section is the ops contract for making sure extraction is
enabled.

### Paid extraction rollout

Keep `TORTOISE_ARM_PAID_EXTRACTION_CAP=0` until the `org_credit_ledger`
migration has committed and the service role can reach `credit_summary`,
`credit_month_usage` and `credit_meter_capture`. Restart all workers with
the flag enabled together. A hosted worker that finds the summary RPC
missing at startup retains the included hard cap and legacy meter until
restart. Other probe failures block startup. Verify the migration before
retrying. Keep funding disabled until all workers use the ledger.

A `credit-paused` receipt stores turns without extracting. Inspect
`credit_pause_reason` for `cap`, `balance` or `unavailable`. For
`unavailable`, check usage reads and meter failures before retrying.
A `m2-retry-deferred` receipt leaves the stored session pending another
extraction attempt. Neither receipt confirms successful extraction.

### Env keys (set on `tortoise-y4mjjq`/Fly; GitHub Actions secrets are the source)

| Key | Provider | Default model | Notes |
|-----|----------|---------------|-------|
| `OPENROUTER_API_KEY` | OpenRouter (aggregator) | `deepseek/deepseek-chat` | First in priority; one key → many model families |
| `DEEPSEEK_API_KEY` | DeepSeek | `deepseek-flash` | Cheapest-tier default, and the analyzer's model too (`analyze._LLM_PROVIDERS`). NOT `deepseek-chat`: that id is retired and the provider answers 200 while silently serving `deepseek-flash`, so naming it made the configured model differ from the model used (#4129) |
| `OPENAI_API_KEY` | OpenAI | `gpt-4o-mini` | |
| `GEMINI_API_KEY` | Google Gemini | `gemini-2.0-flash` | Also used by MCP tooling — its presence here does NOT alone prove session capture is enabled |
| `FIREWORKS_API_KEY` | Fireworks AI | `accounts/fireworks/models/deepseek-v4p1-flash` | Primary Western zero-retention lane (#16265); ordered failover to Together, then strict-ZDR OpenRouter. Optional deploy secret (warn-only gate); verify the live snapshot slug before cutover (`TORTOISE_FIREWORKS_MODEL` overrides it). |
| `TOGETHER_API_KEY` | Together AI | `deepseek-ai/DeepSeek-V4.1-Flash` | Secondary Western zero-retention lane (#16265); used after Fireworks and before strict-ZDR OpenRouter. Optional deploy secret (`TORTOISE_TOGETHER_MODEL` overrides the snapshot id). |
| `VENICE_API_KEY` | Venice.ai | `deepseek-v4-flash` | The #1549 rotation lane, OpenAI-compatible at `/v1`; serves the same documented flash model as the direct DeepSeek lane. ⚠️ **Last** in the SESSION-lane priority (`sdk._SESSION_LLM_PROVIDER_PRIORITY`, #8133), so there it never takes a capture over from a legacy key; a venice-ONLY deployment captures and extracts either way (it is a standalone primary in `model_adapters.resolve_extractor_provider`). The **hosted v2 lane does NOT walk that priority**: it resolves through `resolve_extractor_provider` → `build_extractor_model`, which rotates over the whole configured pool per the #1549 pilot (`model_adapters._build_routing_model`), so with three keys set (`venice 0.50 / openrouter 0.35 / deepseek-direct 0.15`) venice serves **~50%** of hosted extraction calls. Set the key expecting that share and that lane's cost/quality mix, not a fallback-only role |
| `TORTOISE_SESSION_LLM_MODEL` | — | per-provider default | Override, format `<provider>:<model>`; the provider must match the key that is set. **On the hosted deployment `deploy-hosted.yml` sets this unconditionally** — from the GitHub secret if present, else the versioned default for the highest-priority configured provider (`openrouter:google/gemini-2.5-flash` when OPENROUTER_API_KEY is present or no provider key is set, with matching Western defaults when only FIREWORKS/TOGETHER is set). An absent GitHub secret still overwrites a hand-set Fly value with the versioned default (#4126). Unset for self-hosters, where the per-provider default applies. |
| `TORTOISE_SESSION_LLM_MOCK` | — | unset | **TEST-ONLY** seam (`1` = offline MockModel). **NEVER set on Fly** — it counts as *configured* for the extraction gate, so a deploy with it set passes the gate while captures silently write offline MockModel points (see Verification procedure step 1) |

Provider priority when MULTIPLE keys are set (first configured wins):
`openrouter → deepseek → openai → gemini → venice → fireworks → together`
(`sdk._SESSION_LLM_PROVIDER_PRIORITY`, #8133 / #16265). The hosted v2 lane
still puts Fireworks first via `model_adapters.resolve_extractor_provider`.
A key is only ever sent to the provider that issued it (#329).
`ANTHROPIC_API_KEY` is deliberately NOT consumed (#722) — its presence must
never be assumed to enable capture. `tortoise doctor` reports the resolved
provider/model and fails in hosted mode when the key is missing.

### Provider choice guidance

- **Recommended default:** `DEEPSEEK_API_KEY` + default `deepseek-flash` —
  cheapest viable tier, zero extra config.
- **Aggregation / future model swaps:** `OPENROUTER_API_KEY` — one key covers
  many model families (`openrouter:deepseek/deepseek-chat`, …) with per-route
  cost control.
- The key must exist on BOTH GitHub Actions secrets (deploy source —
  `deploy-hosted.yml` sets Fly secrets from GH secrets) and the running app
  (`fly secrets list -a tortoise-y4mjjq`). A GH-secret miss ships a deploy whose
  captures STORE turns but never extract into memory; the deploy workflow
  warns (warn-only by design, #1346 — a fail-closed gate here held ALL deploys
  for 2+ days) so the miss is visible without blocking the rest of the API.

### Cost bounds per capture

Bounds enforced by `capture_session` (tortoise/hosted_api.py — the **hosted** lane's
handler; the same-named `TortoiseSDK.capture_session` method lost its public name to #4282 and
survives as the private `_capture_session`, so both lanes still enforce these bounds). **A missing
provider key is not a gate** (#3892): a keyless capture is STORED (turns only)
with extraction skipped, so it never refuses and never reaches the 402
estimate below (the keyless path mints zero non-episodic points). The
extraction-bearing path is bounded IN ORDER:

1. **Turn cap** — `MAX_SESSION_TURNS = 500` → `400` above it.
2. **Points quota (pre-write estimate)** — `402` when the extraction-aware
   estimate exceeds the team's points quota. Estimate:
   `est = 3 × Σ_turns min(sentences, MAX_EXTRACTIONS_PER_TURN=200)`
   (`sdk._session_extraction_estimate` — the default v2 lane; sentence count
   is capped per turn — the #329 flood gate). Skipped entirely on the keyless
   path, which extracts nothing.

No sessions quota: the flat `max_sessions = 1000` was removed in **#4010** —
sessions are unlimited for every tier, and a stored `Team.max_sessions` is
deliberately not honoured as a cap.

Free-tier interplay (product/pricing.json): `max_graph_nodes: 10000` is the
points-quota numerator for NON-episodic Points only (turn Points / Session /
Event are episodic and don't count), and `included_write_ops_per_month: 10000`
is the write-ops budget. Worst-case node amplification per turn: 200
sentences × 3 = 600 nodes (v2 default), so a full 500-turn session is ~300K
estimated nodes — for an extraction-bearing capture, always stopped by the 402
gate BEFORE any write. In practice the
cheap-tier models extract far fewer points than the cap; the estimate is the
fail-closed upper bound.

**Dollar cost:** depends on the provider's then-current pricing and the
transcript length (5,000-char truncation per turn in `_session_llm_transcript`).
All four default models are cheap-tier (`deepseek-flash`, `deepseek/deepseek-chat`,
`gpt-4o-mini`, `gemini-2.0-flash`). At free-tier volumes (10K write ops/month)
per-capture cost is fractions of a cent — the quota gates above are the hard
stop, not spend; monitor spend via the provider dashboard.

### Verification procedure

```bash
# 1. Provider key present on the running app AND the MOCK test seam ABSENT.
#    MOCK=1 counts as 'configured' for the extraction gate — a deploy with it set
#    passes the gate but every capture writes offline MockModel points. The
#    deploy workflow's verify-secrets step cannot check this (MOCK lives on
#    Fly's env, not GitHub secrets) — it is an operator checklist item:
fly secrets list -a tortoise-y4mjjq | grep -E "OPENROUTER|DEEPSEEK|OPENAI|GEMINI"
if fly secrets list -a tortoise-y4mjjq | grep -q TORTOISE_SESSION_LLM_MOCK; then
  echo "FAIL: TORTOISE_SESSION_LLM_MOCK is set on Fly — remove it (TEST-ONLY seam, never prod)"; exit 1
fi

# 2. Doctor reports the resolved provider/model (hosted mode FAILS on
#    provider-missing — rc 1):
fly ssh console -a tortoise-y4mjjq -C "python -m tortoise doctor"

# 3. Live capture smoke (needs FalkorDB up + a real team JWT):
curl -s https://api.premiselabs.co/health/ready    # {"status":"ok","db":"connected"}
# POST /v1/sessions with a team token → expect 200 + "extraction_mode":"llm".
# A 200 with "extraction_mode":"no-provider" = no key: turns stored,
# extraction skipped. "extraction-disabled" = the team turned extraction OFF.

# 4. Local hermetic E2E (offline — MockModel seam, exercises the full path):
RUN_HOSTED_E2E=1 python -m pytest tests/e2e/hosted/ -q -rs
```

**Credentials needed for the LIVE smoke** (not available to repo automation):
Fly org access (`flyctl auth`) for `fly secrets list` / `fly ssh console`, and
a Supabase team JWT for the authenticated capture call. As of 2026-08-14 the
live `api.premiselabs.co` reports `{"status":"ok"}` on `/health` but
`/health/ready` returned `Database unreachable` — verify FalkorDB connectivity
before relying on a capture smoke (#1197).

**Deploy checklist (operator, before/after each deploy-hosted run):**

- [ ] ≥1 LLM provider key in GitHub secrets (the deploy warns if absent — warn-only per #1346, so without one every capture STORES its turns but extracts nothing into memory)
- [ ] `TORTOISE_SESSION_LLM_MOCK` is NOT set on Fly (`fly secrets list -a tortoise-y4mjjq | grep TORTOISE_SESSION_LLM_MOCK` → empty). MOCK=1 is a TEST-ONLY seam that counts as configured for the extraction gate — a deploy with it set passes the gate while captures write offline MockModel points. NEVER set it on Fly.

## 5. Dashboard Deploy

```bash
# Build and deploy dashboard
cd apps/dashboard
npm run build
wrangler pages deploy dist --project-name=tortoise-dashboard
```

## 6. Availability & Machine Topology — routing checks, autostop policy, and the single-volume ceiling (#2850)

**App:** `tortoise-y4mjjq` (region `iad`). **Status:** 2026-09-12 — the routing
check was changed from HTTP to TCP, and the machine lifecycle policy was made
explicit (§6.2, §6.4). A separate non-routing `[checks.loop_liveness]` entry is
now **live** (§6.0, §6.4): it is deploy-gating and targets the 9090 listener
added by #3062, whose precondition was verified on the live machine 2026-09-17
(§6.0). Genuine
2-machine redundancy
is still **not** achievable as a config-only change — §6.3 says exactly what
blocks it and what would have to change. The redundancy work remains an operator
decision; it was not attempted here.

### 6.0 Merge order — the #2850 fix landed independently; the follow-up is now live

**The top-level `[checks.loop_liveness]` entry is now LIVE (#3447, 2026-09-17).**
It landed only after its #3062 precondition was verified on the live machine
(evidence below). The #2850 core fix — the TCP routing check and the explicit
lifecycle policy — shipped first and independently, carrying **zero deploy-gate
risk**; that check was the only deploy-gate hazard, and it is now safe to gate on.

**Why it was split out (historical).** `flyctl`'s deploy health wait
(`WaitForHealthchecksToPass`, `internal/machine/leasable_machine.go`, called from
`machines_deploymachinesapp.go`) counts **`len(cfg.Checks)`** — the top-level
`[checks]` table — *plus* service checks, and then requires **every reported
check** to be passing. There is no informational/readiness filter in the deploy
path and `kind` is not consulted. Because
`.github/workflows/deploy-hosted.yml` auto-deploys on any push touching
`fly.toml`, shipping the check before its 9090 listener exists (that listener is
added by #3062) would fail the deploy after `--wait-timeout 420`, retry **5×**
with a 45 s sleep — **~35 minutes of failing deploys, each retry
rolling/replacing the sole production machine** (~85 s cold-boot outage each
time). Routing was never at risk; the deploy gate was. Deferring the check
removed the only source of that hazard from that PR; #3447 landed it once the
precondition below was verified.

- **This PR is safe to merge and deploy independently.** The TCP routing check
  rides `internal_port = 8000`, which the deployed image already listens on, so
  the deploy gate passes with **no dependency on #3062**.
  `deploy-hosted.yml` will auto-deploy on merge — that is expected and safe.
- **The ordering constraint is now SATISFIED (#3447).** The check landed only
  after #3062 was deployed, so the image and the check are in sync. `#3062`
  ships `monitoring.start_health_listener`
  (`_HealthzHandler`, bound to `0.0.0.0` via `HEALTHZ_BIND` /
  `TORTOISE_HEALTHZ_BIND`, serving unauthenticated `/healthz`). Verification
  evidence, captured 2026-09-17 against `tortoise-y4mjjq`:

  ```bash
  # VERIFIED: LOCAL address 00000000:2382 (= 0.0.0.0:9090), not the
  # loopback-only 0100007F:2382. The check asserts BOTH facts that matter: the
  # port is listening, AND it is bound on the wildcard address rather than
  # loopback. `/proc/net/tcp` and `grep` are both
  # present in the image; `ss`/iproute2 is NOT (Dockerfile.hosted installs only
  # curl + build-essential), so an `ss` probe prints "ss: not found":
  fly ssh console -a tortoise-y4mjjq -C "grep ':2382' /proc/net/tcp"
  # VERIFIED: http=200 from a token-less request — {"status":"ok",
  # "loop_age_ms":67.7,"loop_stale":false}:
  fly ssh console -a tortoise-y4mjjq -C "python3 -c \"import urllib.request as u;print(u.urlopen('http://127.0.0.1:9090/healthz',timeout=5).status)\""
  ```

  Both outputs were as expected, so the follow-up (#3447) landed. #3062 merged
  2026-09-13T02:45:10Z and the machine was redeployed after it (last update
  2026-09-16T18:49:30Z), so the listener is **deployed**, not merely present in
  the image.

### 6.1 What happened (2026-09-10, ~19:10–20:35 UTC)

- Public API unreachable ~35 min. Fly's proxy logged `[PR01] no known healthy
  instances found for route tcp/443` continuously for `/health`, `/v1/organizations`,
  `/v1/sessions`, `/mcp/`.
- `flyctl machines list` showed exactly **one** machine, state `started`,
  `CHECKS 0/1`.
- From **inside** that machine: port 8000 listening, `/health` answered 200
  `{"status":"ok","db":{"ok":true,"latency_ms":322.8}}`, loadavg 0.05, 3 GB
  of 4 GB free. **The app was healthy the entire time; only the
  health-check → routing path failed.** The original "the app wedges / the event
  loop is blocked" diagnosis is wrong and superseded by this evidence.
- Check flapped: `✗ 19:13:26 → ✓ 19:20:41 → ✗ 19:21:11 → ✓ 19:24:26 → ✗ 19:25:43`;
  it recovered on its own ~20:35 with no intervention. Throughout, the machine
  was never stopped or restarted by the failing check — de-registration takes it
  out of the router only, and when the check passed again it was re-added. (The
  manual `fly machine restart` at 19:32 was an operator action, not a platform
  response to the check.)
- Mechanism: `/health` performed a FalkorDB round trip. Steady state was
  250–330 ms, but real socket timeouts occurred; when a stall outlasted the
  check's window Fly marked the **only** machine unhealthy and removed the sole
  route. The browser saw a CORS error because a failed response carries no
  `access-control-allow-origin` header.

The flap only became an outage because of three independent defects:

| # | Defect | Status |
|---|---|---|
| 1 | `path = "/health"` was coupled to a downstream — process liveness inherited every DB/probe stall | **mitigated in the app** — `hosted_api.health` (`@app.get("/health")`) returns 200 unconditionally with `status` = `ok`/`degraded`; DB truth lives in `/health/ready` (`hosted_api.health_ready`). `status` is `ok` only when `db.ok` **and** `backup_watcher.ok` **and** `record.ok` are all true (the three-term rule and its rationale: §4.1.1); read `backup_watcher.state` for which: `running` and `disabled` are `ok` (`disabled` = no sweep config, or `BACKUP_WATCHER_DISABLED=1`), while `stopped` (started, thread gone), `failed` (wanted, the start raised — `backup_watcher.error` carries it) and `unknown` (metadata unreadable) are not. Before this, a watcher that never started was invisible on `/health` while the process served normally (#2851/#2922: ~31 days). `backup_watcher.expected` rides every state and is what disambiguates `disabled`: `true` = this boot intended to run the watcher (it is a host where backups were supposed to be on — the hosted-boot marker), `false` = the non-hosted/TestClient default. It is a reader's disambiguation and does **not** affect `status`/`ok`. `change_feed` (#9208) reports how many graphs' event feeds are DEGRADED in this process (`{degraded, feeds, stages}` — counts only, no graph names, because the endpoint is unauthenticated), which is the ONLY view of that state from outside: it is process memory whose acknowledgement is a Python call (`event_store.clear_degraded`) inside the process, so a 503 on `GET /v1/events` with `change_feed.degraded: true` on this worker means clear it there or restart that worker. It deliberately does **not** fold into `status` — folding it would restart-loop the worker holding the only acknowledgement path |
| 2 | Routing was decided by an **HTTP** service check, so any application-level latency (probe latency, event-loop queueing) could de-register the only machine | **fixed in config** — `[[services.tcp_checks]]` is kernel-served, so it is not starved by event-loop/thread-pool scheduling and a slow/starved app no longer de-registers the machine (§6.4); the application-level liveness signal is the now-**live** non-routing `[checks.loop_liveness]` check (§6.0/§6.4), which cannot affect routing |
| 3 | One machine + an implicit, undeclared lifecycle policy | policy now explicit (§6.2); machine redundancy **blocked** (§6.3) |

### 6.2 Machine lifecycle policy — now declared in `fly.toml`

`fly.toml` previously declared **none** of `auto_stop_machines`,
`auto_start_machines`, `min_machines_running`, so production ran on platform
defaults that appeared nowhere in the repo. Fly documents the defaults and the
semantics in the `[[services]]` section of the [config reference](https://fly.io/docs/reference/configuration/#the-services-sections):

| Key | Default if absent | Set now | Deliberate choice |
|---|---|---|---|
| `auto_stop_machines` | `"off"` | `"off"` | **Never stop.** A stopped sole machine means zero healthy instances (the #2850 signature) and the next request waits out an ~85 s cold boot. This restates the effective default — no behavior change, no cost change. |
| `auto_start_machines` | `true` | `true` | Fly's explicit "run continuously" recipe is `off` + `false`. We deliberately keep `true`: it turns autostart back into a self-heal path, so a machine that is genuinely **stopped** (operator stop, host failure, crash-loop give-up) is started again by the next request. It does **not** apply to a de-registered machine: de-registration removes the machine from the router only — the machine keeps running, is never stopped or restarted, and is re-added to routing when its check passes again. Fly recommends both-on or both-off (to avoid machines that never start *or* never stop). We deliberately take the never-stop side, which cannot strand a stopped machine. |
| `min_machines_running` | `0` | `1` | Availability floor: ≥1 machine warm in the primary region. Fly documents this as **inert unless `auto_stop_machines` is `"stop"`/`"suspend"`**, so today it is declarative intent; it becomes load-bearing the moment autostop is enabled or a second machine exists. |

**Why `auto_stop_machines` matters here specifically:** a failing service check
only *de-registers* a machine from routing — it never stops it. But once the
check has taken the sole machine out of routing, public load is zero by
definition, and Fly Proxy's autostop loop is what would then decide whether to
stop (or suspend) it for idleness. Fly's default when the key is absent is
`"off"` (never stop). Setting it explicitly to `"off"` guarantees that a
de-registration cannot cascade into a cold stop — otherwise a routing glitch
would become an ~85 s cold start on the next request. Availability/cost
tradeoff: keeping ≥1 machine warm is ~\$21.40/mo on §6.5's dated 2-core
snapshot (≈+\$1.4/mo for the 2→4 shape step, plus §6.5's dated-vs-live gap —
see §6.5), which is already paid today
because the app serves continuously; the counterfactual is an unpredictable
cold-start outage for ≈\$26/mo of savings at the declared 4-core shape and
today's rates (~\$21 on the dated sheet) — understated by ≈\$5 if you read the
snapshot figure alone — which is not worth it for a P0 API.

Two Fly behaviors operators expect but do **not** get (both from the
[health-checks reference](https://fly.io/docs/reference/health-checks/)):

- A failing service check **never restarts or stops** the machine — it only
  removes it from routing. The process keeps running (in #2850 it stayed alive
  and answered on loopback throughout the outage), and the machine is **re-added
  to routing when the check passes again** — re-registration is a router
  decision, not a machine lifecycle action, so no stop or restart is involved.
  Restarting is a separate, manual step reserved for a genuinely *wedged*
  process (`fly machine restart`, as used at 19:32 in #2850).
- Autostop/autostart **never creates or destroys** machines — it only
  starts/stops machines that already exist. So `min_machines_running` can never
  *manufacture* redundancy (see §6.3).

Do not raise `min_machines_running` to `2` without doing §6.3 first. With one
machine it is a silent no-op (no error, no second machine, no additional
resilience) — the dangerous kind of config change.

### 6.3 Can we run ≥2 machines? Not with this volume, and not with this app yet

**Plain answer: `min_machines_running = 2` is not achievable today.** It would
neither fail to boot nor help — it would be a no-op. Redundancy needs three
transitions, and only the first is Fly configuration:

**(a) The volume is single-attach.** Fly volumes are one-to-one with machines:
"You need to run as many volumes as there are Machines… A Machine can only mount
one volume at a time and a volume can be attached to only one Machine"
([Volumes overview](https://fly.io/docs/volumes/overview/)). `fly.toml` has
`[[mounts]] source = "tortoise_api_data" → /data`, so a second machine **cannot**
mount that volume. A hand-rolled second machine pointing at the same source
fails at the platform level, not silently. `fly scale count 2` is the supported
path: flyctl creates a **new** volume per new machine when no unattached volume
exists — i.e. *volume-per-machine*, not a shared volume. (Also note: with a
volume attached, only the `rolling` deploy strategy is available — `canary` and
`bluegreen` are refused for volume-mounted apps, which is why `fly.toml`
`[deploy] strategy = "rolling"` is not a free choice.)

**(b) The app is not horizontally scale-ready.** It keeps request- and
background-critical state **in process memory**, so a second machine would
serve *divergent* answers, not more capacity:

| State | Symbol(s) (module scope, `tortoise/hosted_api.py`) | What breaks with 2 machines |
|---|---|---|
| Index-job registry + ownership | `_INDEX_JOBS`, `_INDEX_JOB_OWNERS` | `GET /v1/index/{github,docs}/{job_id}` polled on the other instance → 404; `POST /v1/index/*` in-flight dedup (`is_new`) stops working |
| Dream queues/tasks | `_DREAM_QUEUES`, `_DREAM_TASKS` | background work duplicated or stranded per instance |
| Provisioning / org-create / invite locks | `_PROVISION_LOCKS`, `_ORG_CREATE_LOCKS`, `_INVITE_ORG_LOCKS` | **shared when Supabase control plane is armed** (#17954: `hosted_coordination.SharedLock`, renewed through worker completion). PostgREST must forward `x-hosted-lease` so the write transaction can verify ownership and hold the lease row through commit. `_ORG_CLAIM_LOCKS` is registry-lane only. Remaining `threading.Lock` dicts (`_ORG_MINT_LOCKS`, `_COMMIT_LOCKS`, `_NEW_ORG_PROVISION_LOCKS`, `_SWEEP_ORG_LOCKS`) are still process-local |
| GitHub OAuth CSRF states | `_GITHUB_STATES` | **shared when Supabase control plane is armed** (#17954: `hosted_coordination.kv_put` / atomically-consumed `kv_consume`, both REST and MCP connect paths); in-process fallback remains for selfhost/registry |
| Daemons + drill cooldown | BackupWatcher poll, `_guarded_step` periodic loops, `_LAST_DRILL_AT` | **lease-gated when Supabase control plane is armed** (#17954: one machine wins a `hosted_coordination` lease per pass, renewed during long steps; an initial store outage allows a logged pass, but failed renewal interrupts the pass and stops subsequent effects; drill cooldown is a shared lease). Capture-intake sweep tenant registry remains process-local |
| Per-IP / per-key rate-limit buckets | `_SENSITIVE_BUCKETS`, `_SIGNUP_BUCKETS`, `_SESSION_BUCKETS`, `_CLAIM_BUCKETS`, `_RECOVER_*`, `_INVITE_ACCEPT_*` | effective limits multiply by the machine count; anti-abuse budgets become per-instance |

> **#17954 status (shared coordination slice):** `tortoise/hosted_coordination.py` + migration `20261231240000_hosted_coordination.sql` give the hosted lane a control-plane-backed shared KV and lease store (no new dependency, no FalkorDB working-set RAM). The full remaining multi-machine ledger — including every `/data` path — is `tortoise/worker_topology.py::MULTI_MACHINE_GUARDS`, not this table.

**(c) `/data` state would fork, and the durable DB must be shared — but the
embedded fallback is not a state-split risk.** A per-machine volume means a
per-machine `/data/ingest` corpus: `/v1/index/docs` re-runs on the other machine
re-fetch the corpus (the hash-dedup cache is volume-local), and any state under
`/data` stops being a single source of truth. Graph data itself is fine — it
lives in FalkorDB Cloud, selected by `TORTOISE_DB_URI`. The embedded fallback
(`TORTOISE_DB_PATH`, default `/data/tortoise.db`; resolved by
`hosted_api._resolve_embedded_db_path`) is per-machine, **but it is unreachable
in production, so it cannot silently split state**: `entrypoint.sh` resolves the
DB target in order — an explicit `TORTOISE_DB_URI`, else `FALKORDB_CLOUD_URI`,
else if `FLY_APP_NAME` is set it prints `FATAL — FALKORDB_CLOUD_URI not set in
production. Refusing to start with no durable DB.` and **exits non-zero**
(fail-closed by design). In hosted production (`FLY_APP_NAME` set) the selected
URI must begin with `rediss://` (TLS): a plaintext `redis://`/`docker://`
`TORTOISE_DB_URI` or `FALKORDB_CLOUD_URI` also refuses to boot.
Embedded redislite is selected only in the final `else`
branch, reachable only when `FLY_APP_NAME` is unset (local/dev). A production
deploy missing `FALKORDB_CLOUD_URI` therefore does **not** boot into two SQLite
files — it refuses to start. The real constraint is the inverse: because
embedded is not a production option, **both** machines must reach the same
durable DB — and any machine that cannot must fail closed, as `entrypoint.sh`
already enforces.

**What would have to change, in order, if we want ≥2 machines:**

1. Move the in-process state in (b) to a shared store (Supabase/Redis) or make
   it explicitly instance-local (e.g. make index-job polling instance-affine).
   Partly landed by #17954 for CSRF state, provisioning/org-create/invite locks
   and daemon leases (control-plane coordination); index jobs, dream queues,
   rate-limit budgets and the remaining `/data` paths stay open in
   `worker_topology.MULTI_MACHINE_GUARDS`.
2. Decide `/data`'s role: per-machine volume (accept the fork; ingest staging
   is reconstructible), shared object storage (R2, already provisioned for
   backups), or drop the mount. Do not share one volume — it is not possible.
3. Provision the second volume + machine: `fly volumes create tortoise_api_data_2
   --region iad --size <same-GB-as-existing>` then `fly scale count 2`, or let
   `fly scale count 2` create the volume. **Use `fly scale count` / `fly machine
   clone`** — a machine created with `fly machine run` has an empty process
   group and will be flagged ORPHAN by the #1896 pre-deploy guard
   (`.github/scripts/check-fly-machines-guard.py`), blocking deploys.
4. Only then does `min_machines_running` have any effect. It can never create
   or add redundancy — with the current one-machine, single-attach-volume,
   in-process-state topology `min_machines_running = 2` is a **silent no-op**,
   and it stays a no-op until both machines above actually exist. Once they do,
   `2` with `auto_stop_machines = "stop"` keeps both warm; `1` keeps one warm
   and lets the proxy stop the other when idle. With `auto_stop_machines = "off"`
   every machine always runs and `min_machines_running` stays declarative.
5. Re-verify `fly checks list` shows every machine healthy **before** trusting
   the second route, and confirm the deploy gate still passes
   (`TORTOISE_DB_URI` is derived at boot by `entrypoint.sh`; a machine whose
   volume failed to attach must not be mistaken for a healthy one).

**Cost of the decision (§6.5 for the derivation):** a second
`shared-cpu-2x:4096MB` machine adds **+\$21.40/mo** in `iad`, plus its volume at
\$0.15/GB/mo — roughly **\$42.80/mo total compute** for the two-machine fleet,
double today's compute run-rate. Both figures are on §6.5's dated 2-core basis,
so at the 4 cores the file declares they UNDERSTATE, in two separate terms:
+≈\$1.4/mo per machine for the 2→4 shape step, and a further ≈+\$4/mo per machine
for the 2026-11-21 rates being higher than the dated sheet (a today's-rate
4-core box is ≈\$26.76 vs the \$21.40 this paragraph uses) — so ≈+\$5/mo per
machine in total, never an overstatement; §6.5 owns the re-derivation. That is
material: it is the operator's call,
not something to enable quietly. What was done instead costs **\$0** and removes
the dominant failure mode (§6.2 + the app-side `/health` fix + the TCP routing
check in §6.4).

### 6.4 Health checks — the TCP routing check and the live loop-liveness check

`fly.toml` carries **two checks**: the kernel-served TCP routing check, which is
not an HTTP probe of the application on the routing path, and the now-**live**
non-routing top-level `[checks.loop_liveness]` check (#3447), whose contract and
rationale are recorded at the end of this section.

**Routing check — `[[services.tcp_checks]]`** (rides the service's
`internal_port = 8000`; `interval = "15s"`, `timeout = "5s"`,
`grace_period = "420s"`). This replaced `[[services.http_checks]]` +
`path = "/health"`.

- A TCP check's connect is served by **the kernel** on the listening socket, so
  the check **is not starved by event-loop or thread-pool scheduling**: the
  kernel completes the handshake even while the application is slow. That is a
  much wider safety margin than an HTTP check's, but it is **not** "cannot
  fail". A connect still has to be *accepted*, and a kernel check passes only
  while the listening socket's **accept backlog** has room — an application that
  never returns to `accept()` for long enough will eventually have new
  connections dropped/refused and the check will fail. The change sheds a large
  class of failure modes (application-level latency, DB stalls, executor
  saturation), not all of them.
- **Deliberate tradeoff: TCP proves *reachable*, not *ready*.** A wedged-but-
  listening process — accepting connections, doing no useful work — passes this
  check and therefore stays routable. That is the accepted price of never
  letting application latency remove the only route; the readiness signal
  deliberately lives elsewhere (`/health/ready`, and the 9090 liveness check in
  §6.4).
- Fly's documented semantics for a failing *service* check are that the proxy
  stops routing to the Machine and the Machine is not restarted or stopped — so
  with an HTTP check, application latency could **de-register the only machine**
  (the #2850 outage). With TCP the same latency can only make a response slow,
  and cannot by itself remove the route (the accept-backlog case above is the
  remaining, far narrower, path to a failed check).
- `[[services.*_checks]]` has **no `port` key** — a service check always rides
  the service's `internal_port`, so it cannot be pointed at 9090.
- `timeout = "5s"` against a 15 s interval (was 15 s/15 s — a 1:1 ratio with
  zero headroom, so a hung probe consumed its whole period). A kernel accept is
  effectively instant (Fly's `tcp_checks` default timeout is 2 s); 5 s is
  generous headroom, not a latency budget.
- `grace_period = "420s"` (was `"180s"`; raised by **#13674**) is a
  deliberately generous carry-over, not a requirement of the TCP check. The app
  binds `0.0.0.0:8000` **immediately** on start: `entrypoint.sh` states it, and
  `hosted_api._lifespan` spawns the ~85 s torch/model pre-warm as a
  `daemon=True` thread that never blocks bind — so once `exec` runs, the
  listening socket exists within seconds and the model load does not gate a TCP
  connect.

  ⛔ **WHAT CHANGED AND WHY 180s STOPPED BEING SAFE.** #13674 moved the
  embedder's COLD IMPORT in front of `exec`: `entrypoint.sh`'s
  `_prewarm_embedder` now pays it before uvicorn binds, because that cost is
  **156.5 s of imports alone** (`import torch` 24.1 s + `from
  sentence_transformers import SentenceTransformer` 132.4 s, measured
  2026-11-19 on `tortoise-y4mjjq`, `cpu_kind=shared`, 2 cpus), plus a 39.3 s
  warm construct — ≈196 s before the app can bind at all. A 180 s grace expires
  *inside* that window, so a perfectly healthy cold boot reports a failing
  check; a boot that fails its checks is a restart loop, i.e. the same outage
  wearing a different hat. 420 s = the 196 s measurement + the app's own start +
  ~200 s headroom, and it sits **above the pre-warm's own 300 s bound**
  (`TORTOISE_BOOT_EMBEDDER_WARMUP_TIMEOUT_S`), so a boot that hits that bound
  still has ~120 s to bind and pass a check.

  ⛔ **THE TWO BLOCKS ARE SEPARATE KEYS.** `[[services.tcp_checks]]` and
  `[checks.loop_liveness]` each carry their own `grace_period`; they must be
  raised together or whichever one is left behind still fires inside the boot
  window. `tests/test_health_ready_nonblocking.py` grades **both** against the
  pre-warm's own bound (not against a literal), so a future retune of the
  pre-warm moves both assertions with it.

  ⚠️ **OPEN CONSEQUENCE — the deploy wait was not raised in the same change.**
  `[deploy] wait_timeout = "5m"` and CI's `flyctl deploy --wait-timeout 420`
  (`.github/workflows/deploy-hosted.yml`) are now **not** above boot +
  `grace_period` (≈196 s + 420 s ≈ 616 s), so the invariant this section used to
  state no longer holds for a genuinely cold boot. Raising it is bounded by the
  deploy workflow's own per-attempt `timeout -k 30s 11m` (660 s) and its
  65-minute job cap, so it is a measured retune of all three numbers, **not** a
  one-line edit — tracked separately rather than guessed here. Until it lands,
  a cold-boot deploy relies on the workflow's 5-attempt retry loop.

**Live — non-routing check, top-level `[checks.loop_liveness]` (#3447).** Shape:
`type = "http"`, `port = 9090`, `path = "/healthz"`, `interval = "15s"`,
`timeout = "5s"`, `grace_period = "420s"` (#13674 raised it with the TCP check;
see the boot-window derivation above — the two keys are separate and must be
raised together). It shipped in `fly.toml` only after
the §6.0 precondition was verified (2026-09-17: `00000000:2382` and `http=200`).

- **Top-level checks do not affect request routing — but they DO gate
  `fly deploy`.** Fly's config reference scopes them to "independent health
  checks that don't affect request routing"; the proxy ignores them when
  choosing where to send traffic, so the 9090/`/healthz` signal can never take
  the app offline. That is *not* the whole story: `flyctl`'s deploy health wait
  counts top-level checks too (see the "Determined" block in §6.9 and §6.0), so
  a failing or mis-bound `loop_liveness` check **blocks a deploy** even though it
  cannot de-register the machine. The check is therefore **routing-inert but
  deploy-gating** — which is exactly why it was deferred until its 9090 listener
  (from #3062) was deployed and verified on the live machine (§6.0).
- Top-level checks **require** `port`, and Fly requires that port to be bound on
  **`0.0.0.0`**. The application-side contract is
  `monitoring.start_health_listener` (added by **#3062**): it binds `0.0.0.0`
  (`HEALTHZ_BIND`, overridable via `TORTOISE_HEALTHZ_BIND`) and serves `/healthz`
  **unauthenticated by construction**; that deployed-image verification is now
  complete (§6.9 #2).
- The interface contract for the listener is: `GET /healthz` returns **503**
  only when the loop is STALE **AND** IDLE, else **200**
  (`503 if (stale and idle) else 200` — `tortoise/monitoring.py`). A stale loop
  with a request in flight still reports 200, so this check does **not**
  reliably surface a true wedge; it errs toward 200, the safe direction for the
  deploy gate it feeds.

#### 6.4.1 The `grace_period` clamp — an open, testable question (NOT a fact)

**Status: unconfirmed — treat the clamp as a hypothesis, not a fact.** The
`hosted_api.health` docstring (`tortoise/hosted_api.py`, `@app.get("/health")`)
claims that "Fly caps the http_check grace period at 60s", attributed to the
\#338 fix.
Independent research could **not** confirm this: no such cap appears in Fly's
config reference, in `flyctl`, or in `fly-go`, and `flyd` is closed-source, so an
undocumented server-side clamp cannot be ruled out. The honest position is
**unconfirmed — possibly an undocumented server-side behaviour**. The section
above must not be read as assuming either outcome:

- **If no clamp exists** (what the documented field list implies): the effective
  `grace_period` is the configured `"420s"`. ⛔ **THE "BINDS WITHIN SECONDS"
  PREMISE IS NO LONGER TRUE** (#13674): `entrypoint.sh` now runs
  `_prewarm_embedder` BEFORE `exec`, so the socket does not exist for the ~196 s
  the cold embedder import takes (156.5 s imports + 39.3 s construct, measured
  2026-11-19). The 420 s grace exists precisely to cover that window; the
  ~2 min FalkorDB DNS tail
  (#1381) is surfaced by the deploy workflow's DB health verification, not by this check.
- **If the clamp exists**: the effective grace period is **60 s**, and with the
  pre-warm in front of `exec` that is now **shorter than a cold boot takes by a
  factor of three** — so a clamp WOULD mark every cold start unhealthy. The
  historical worry this bullet used to dismiss as "no longer a cold-start
  hazard" has been RE-OPENED by #13674: it is the same hazard the old HTTP
  check had, reached from the kernel-connect side. §6.9 carries the staging
  test that would settle it, and it matters more now than when it was filed.

**How to test it** (staging app only, never production). The check must be made
to **fail deterministically** — with the normal image the pre-warm delays the
socket by ~196 s but it does exist after that, so on a WARM cache the check
passes and the clamp question is never exercised. Point
the staging service's check at a deliberately **closed port** (or hold the app
down), set `grace_period` above 60 s, start the machine, and record the delay
from machine start to the first failed check in `fly checks list` / `fly logs`.
A first failure at ≈60 s ⇒ the clamp is real; ≈`grace_period` s (or no failure
before grace expires) ⇒ no clamp. `fly config show` only echoes the local
config and cannot answer this. Nobody has run this test yet — it is listed in
§6.9.

#### 6.4.2 A check that can only pass by BEING SERVED — `/liveness` (#10892)

The two checks in §6.4 are **liveness-shaped**: the TCP check's handshake is
served by the kernel, and `9090 /healthz` answers from **state the loop last
wrote**, with a verdict that errs to 200 by design. On 2026-11-04 `api.`
was unusable for ~2 h (and again for ~6 h the same day) while **both reported
`2 total, 2 passing`** — `loop_lag_max_ms: 483685` and `passing` in the same
payload. Neither check can distinguish "answering" from "not answering at all",
and nothing we RAN bounded the absence.

Two halves close that, and neither is a health *reading*:

1. **`GET /liveness`** (`hosted_api.liveness`) — the handler yields to the loop
   once, then increments a per-process counter **for this request** and reports
   the age of the PREVIOUS one, stamped on handler entry (not on delivery, so a
   request that ran the loop and never delivered still counts). If the loop
   cannot run, the coroutine never resumes, so there is no answer to mistake for
   health. By construction it does no I/O of its own (one loop yield, one
   counter increment — no DB and no network); with the loop blocked, `/health`
   and `/liveness` both answer **nothing** inside a 5 s client budget
   (`tests/test_10892_served_liveness.py`, which pins that shape and the
   "handler must not become a state read" regression).
2. **The prober that fails on absence** — `.github/workflows/availability-watchdog.yml`
   probes it as a THIRD step with `PROBE_TIMEOUT_S='5'` (the API probe keeps its
   generous 25 s), `PROBE_EXPECT_STATUS='200'`, its own incident label, and no
   Fly token. `curl --max-time 5` is what turns *no answer* into a DOWN verdict
   and a page — during the outage the app took 9–12 s to `000` from outside and
   ~45 s to the eventual 504, so a 5 s bound alarms within one cycle. The URL is
   in the script's production set (an unrecognised URL is a **DRILL**: `[DRILL]`-titled,
   **never restartable** — but it still PAGES, with a `[DRILL]` label; a drill is
   not silent, it is only non-production. Cases 88b and the e2e(l) arm pin both
   halves) and deliberately NOT restartable — the primary API probe owns restarting the
   machine, and a second restart arm would spend `MAX_RESTARTS_PER_HOUR` twice.
   Pinned in BOTH directions by cases 99 (the step, its label, its production-set
   membership and its 5 s bound), 88b (`000` → `PROD DOWN` + the machine-backed
   prose) and 100 (`200` → UP, exit 0, no incident) of
   `.github/scripts/availability-watchdog.test.sh`; case 101 covers the
   `404` → `PROD DEGRADED` arm, and case 100b the `200`-with-an-INCOMPLETE-body
   arm (a status line is not an answer).

**Blind spots, stated rather than implied.** It detects a loop that cannot
serve — and it also detects a loop that serves slower than the bound, by TWO
mechanisms, because curl's behaviour differs by where the answer stalls:

- an answer that never starts (no status line inside the bound) comes back as
  `000` with a non-zero curl exit → `DOWN` (harness case 93);
- an answer whose **headers** arrive inside the bound but whose **body** never
  does comes back as a healthy `200` with a non-zero curl exit (28 timeout, 18
  partial transfer, 56 recv error — measured: `"200 3.002614"`, `curl: (28) …
  10 out of 40 bytes received`). `probe()` therefore grades an `UP` from the
  status code **only when curl completed the transfer**; an incomplete transfer
  falls through to the same `DOWN`/retry class as `000` (harness case 100b pins
  it for both the liveness arm and the restartable API arm). Without that rule
  a process that flushed headers and wedged mid-body would have read UP — a
  false PASS on exactly the property this arm exists to prove.

What it does NOT detect is a loop that serves slowly *within* the bound: a 4 s
answer passes a 5 s prober. It says nothing about a deploy that never happened
(`check-deploy-staleness.sh`), and it is not a substitute for the TCP check that
catches a dead process. Do **not** replace it with `loop_stale_ms`: reading the
loop's own tick to decide the loop is fine is the exact circularity that let this
outage run unattended.

> **OVERRIDES:** the industry-default liveness shape — a background heartbeat or
> event-loop-lag gauge whose timestamp a health handler reads and reports back
> (`loop_stale_ms` here; `toobusy-js`, `event-loop-lag` or a scheduler-lag probe
> in comparable stacks) — this section's answer is a **served-request counter**
> instead, because the default is the shape that failed on 2026-11-04:
> `loop_liveness`'s predicate is `503 if (stale AND idle) else 200`, and
> `workload_idle` is `False` for any box serving traffic, so it reported
> `loop_lag_max_ms: 483685` and `passing` in the same payload (#10892). A guard
> that errs to 200 whenever the box is serving cannot fail on the outage it
> exists for, and a gauge the loop itself writes is not evidence the loop ran.
> The marker is repeated on #10892, where a lane adopts or replaces this design.

### §6.4.3 What the Fly check now reports, and what it deliberately does not

**#12477: `[checks.loop_liveness]` was the second arm that could not fail.** Its
predicate was `503 if (stale AND idle) else 200`, and `workload_idle` is `False`
for any box serving traffic — the same defect the OVERRIDES above records for
this section's runner-side arm, on the arm that gates deploys. Measured twice
with it live: 2026-11-02 (`#10585`: 97 min wedged, `2/2 checks passing`) and
2026-11-13 (`#12477`: every data request 30–45 s or refused, `2/2 checks
passing`, `wait_bound_breaches.rest` climbing from 0 to 18 while `/health`
answered `status: "ok"`).

The check now fails on any of three terms, each an in-memory read:

| reason | when | why it is honest |
|---|---|---|
| `loop-not-serving` | heartbeat stale **and** work waiting **and** nothing SERVED for `LOOP_STALE_AFTER` (90 s) | the tick alone is not the verdict — #10892's instrument joins it, so a busy loop that is still serving stays green. ⛔ **Two served datums are read and EITHER defeats the term**: the age of the last DATA-PLANE request this process ANSWERED (stamped at the same seam that decides the refusal share, `_count_wait_bound_attempt_if_served` — the one that moves on real traffic) and the age of the last `/liveness` answer. Both are written only when a handler RAN, so neither can be stamped during a real wedge; the `/liveness` stamp ALONE is not enough because its only production poller is `.github/scripts/availability-watchdog.sh` on a `*/5` cron whose header records ~15 min measured delivery, i.e. LONGER than the 90 s window, and it is reachable unauthenticated (measured, #12477 review round 11). A ticker that CANNOT tick is not a wedge: `heartbeat_task_is_dead()` disarms this arm, exactly as #2850 ruled when it disarmed the hard exit |
| `data-plane-failed` | the DB probe's last result is fresh and not ok, **or** too old to vouch for anything (30 s window), **or** no result at all while a probe is in flight past that window, **or** no result within `max(120 s, 4 x stale window)` of this app instance's lifespan entry (the probe reset — NOT of process start, which is #12630), **or** the REFRESHER TASK NEVER STARTED (`probe-refresher-never-started`) | the refresher task runs on the loop, so a wedge stops it refreshing — and the check reads it with `peek()`, never `snapshot()`, so the check cannot refresh its own evidence. The never-produced arms are what stop this term from being silently inert: the start-failure flag is recorded where the startup `try/except` logs it, and the uptime bound covers the shapes the flag cannot see (a lifespan that fails later, a task cancelled by a re-entered lifespan, a probe that never gets its turn) — all of which report `in_flight: False` and read `unknown`, which is GREEN, otherwise forever (#12477 review round 11-12). The bound is generous so a cold start never reds the deploy gate |
| `requests-refused` | **SHARE**: ≥ `TORTOISE_WAIT_BOUND_HEALTH_MIN_SHARE` (0.5) of at least `TORTOISE_WAIT_BOUND_HEALTH_MIN_ATTEMPTS` (5) requests offered to the bound were refused inside `TORTOISE_WAIT_BOUND_HEALTH_WINDOW_S` (120 s) | the bound is breached BY DESIGN for ~2.1% of calls, so the verdict must be about the RATIO, not about volume. Both traffic-dependent forms were measured wrong: a count (10 per window) is blind to the first incident trace (3.5 refusals/min) and a bucket-density reds a HEALTHY box as traffic rises (20% of polls at 120 calls/min, 92% at 300, 100% at 600 — crossover ~3.3 req/s), which would fail every deploy. `~2.1%` is ~2.1% at 1 req/s and at 100 req/s, and a failing plane refuses most of what it is offered at any volume. `refusing: null` means NOT DECIDED (no traffic, too few attempts, or the term disabled by `MIN_SHARE=0`) — an idle plane refuses nobody. The cumulative total still never folds into a verdict (#10185/#10620), and `/health` reports the window as `refusals` without touching `status`. |

Attempts are stamped at the same transport seam that decides a refusal, so the
numerator and the denominator are the same population — and that population is
**data traffic only**. Two separate questions decide membership, and conflating
them was measured wrong twice:

- **what a REFUSAL means** — the instrument's own polls (`/health`, `/liveness`, `/metrics`, `/v1/version`, …) and the documented long routes (`/v1/organizations/{id}/import`, `/v1/sessions/commit`, `/v1/packs/manifests`, `/webhooks/stripe`, `/v1/graphs/trash/{id}/restore`, `/v1/dream`, `/v1/backups*`, `/v1/graphs/{id}/promote`, the `/v1/onboarding/github/*` family and `/v1/index/github*`) are excluded from BOTH sides, because 12 served health polls beside 10 refused data requests measured `share 0.455 -> 200` (fail-open) and 5 legitimate imports beside 5 requests measured `share 1.0 -> 503` (a healthy deploy failing its own gate). A route whose own outbound timeout exceeds the bound (signup/claim on Supabase, the mailer, GitHub) belongs here too: a slow third party is not the data plane failing.
- **what a SERVING proves** — a route the app answers WITHOUT the plane is not demand when it is served: `/.well-known/*` discovery (RFC 8414/9728, public by construction), `/health/ready`, `/health/security`, `/v1/capabilities`, an index-job status (`/v1/index/<x>/<job>`), the `GET`/`DELETE` of `/mcp`, and **every `OPTIONS` preflight** (answered by `CORSMiddleware` before auth and before routing — 8 of them beside 7 refusals measured `attempts 15, share 0.4667 -> 200`). Measured: 8 served discovery requests beside 7 refusals also gave `share 0.467 -> 200`. A **`POST` to the `/mcp` mount root is a tool call and always counts** — Streamable-HTTP starts the SSE response before it dispatches the tool, so the exchange looks "served in 12 ms" even though the work is the plane's. `/oauth/*` and `/register` are excluded from BOTH sides: a grant is awaited without a seam bound and its phase timeouts sum above it.
- A **LATENCY floor** was tried instead of the route rule and measured WRONG in the opposite direction (#12477 review round 8): because a refusal always stamps its own attempt, counting only served requests that spent ≥10% of the bound degenerated to `refusals / (refusals + slow_served)`, which reds a HEALTHY box at five refusals in 120 s (the designed ~2.1% rate reaches that on any busy minute) and left every MCP call as a numerator with no denominator (`attempts 0, total 500, share None` → `/healthz` 200 over a door refusing everything). Do not reintroduce it. The cumulative `/metrics` counter still counts every refusal.
- Two further terms, both added after measurement rather than by reasoning: `control-refused` (≥ 2 refused `/health`/`/liveness` polls in the window — a no-I/O handler that cannot run inside the bound is evidence a healthy box cannot produce, and it is OUT of the data share so it cannot dilute one), and a **cold-start carve-out** (a refusal while a one-time embedder load is in flight is counted but kept out of the window: the pre-warm holds the model lock for ~57 s, so a warming machine would otherwise fail its own deploy).

What it deliberately does **not** do: it is still a **top-level** check, so Fly's
proxy ignores it for routing and a red cannot de-register the machine — it fails
a deploy's health wait and appears in `flyctl checks list`. It still cannot
restart anything (that is `TORTOISE_LOOP_STALL_HARD_EXIT_S` + the
`[[restart]]` policy). And it does not replace this section's runner-side
prober: the two arms answer different questions ("is this instance healthy"
vs "is the product serving"), and the OVERRIDES above is about the latter.

**The wedge now leaves an artifact.** The same stall that used to end in an
`os._exit` with no evidence — measured 2026-11-13, nothing was readable after
the restart — is now captured: a sampler thread takes the LOOP THREAD's Python
stack as soon as the heartbeat is 5 s stale (`TORTOISE_LOOP_BLOCK_SAMPLE_AFTER_S`),
⚠️ **a capture is a CANDIDATE, not a verdict** — the threshold is deliberately
below the largest *legitimate* on-loop operation (a 10 s socket read), so read
the age beside it: `loop_age_s` of 2–10 s is a slow call, tens of seconds or more
is a block. Episodes escalate 10× (5 s → 50 s → 500 s), so a long wedge yields a
handful of captures rather than one per poll. The sampler reports the last one on
`GET /health` under `loop_blocks`, and appends every one to
`/data/loop-blocks.jsonl` (beside the journal, bounded to 200 lines / 512 KB)
where it SURVIVES the restart. Read it after any wedge before restarting again:

```bash
curl -s https://api.premiselabs.co/health | jq '.loop_blocks, .refusals'
# {"episodes": 1, "max_age_s": 612.4, "last": {"at": "…",
#   "loop_age_s": 612.4, "loop_thread": "MainThread",
#   "frames": ["hosted_api.py:… in …", …]},
#  "persist_path": "/data/loop-blocks.jsonl", "enabled": true}
# {"window_s": 120.0, "total": 70, "by_surface": {"mcp": 14, "rest": 56},
#  "attempts": 78, "share": 0.897, "min_share": 0.5, "min_attempts": 5,
#  "refusing": true, …}
```

⚠️ **Residual, stated not implied (#12477 review).** The `data-plane-failed` term
is `probe_db`'s `RETURN 1` against the SDK's **default** projection, not the
tenant graph a request would touch. So a deployment whose *tenant* graph is
unusable while the default one answers (or a keyword-only boot, `#2985`) still
reports `db.ok: true` and this term stays green. The class this closes is the
one measured on 2026-11-13 — refusals and timeouts — not every possible
"serving but wrong" shape.

⚠️ **Residual, stated not implied (#12477 review round 11).** A dead heartbeat
ticker disarms the `loop-not-serving` arm, because #2850 ruled that a ticker
that cannot tick is not a wedge (it disarms the hard exit for the same reason).
The other two terms do not depend on the tick, so the surface is not blind — but
a dead ticker is an instrument fault that this check reports rather than fails
on: it appears in the payload (`loop_ticks`, `loop_stale`) and in the watchdog's
own `heartbeat_task_is_dead()` log line, not as a 503.

⚠️ **And, like the Pages auth arm, it never consults the egress control probe.**
`control_ok()` runs only on the restartable path — the restart decision's own
`if ! control_ok` guard, inside `if [ "$restart_mode" = "DOWN" ]` — because the
disruptive action it guards — a machine restart — cannot happen on a
disarmed arm. So a TOTAL
runner-side egress failure pages `PROD DOWN` from THIS step instead of
`INCONCLUSIVE`, even though nothing is wrong with the machine. See §7.8 (the
INCONCLUSIVE bullet there is scoped to the restartable target) and #11401, which
tracks consulting the control probe for every production arm.

Operator check, one line, from anywhere:

```bash
curl -s -m 5 -w '\n%{time_total}s\n' https://api.premiselabs.co/liveness
# {"status":"ok","served":<N>,"last_served_age_ms":<ms|null>}
# <N> counts requests THIS PROCESS has served, so it must be a NEW number for
# this process. It is NOT monotonic across a restart: the counter resets to 1 on
# a redeploy/machine restart, and that reset is itself the evidence of a restart
# (`tortoise/hosted_api.py`: "a restart starting again at 1 is itself the
# evidence of a restart"). A SMALLER N right after a deploy is healthy, not a
# replayed/cached body. `<ms|null>` is `null` on the FIRST answer this process
# gives and a number from the SECOND on (the age is the pre-increment value, so
# one served request has no previous tick to measure against).
```

### 6.5 Cost reference (what "one machine warm" actually costs)

> ⚠️ **LIST-PRICE ESTIMATES — not a quote — and DATED (snapshot 2026-09-10).**
> These are approximate list-price estimates derived from Fly's published
> per-second and per-GB rates; Fly bills actual usage, so this is not a quote and
> not a guaranteed monthly figure. They assume ONE machine, region `iad`,
> running continuously, and one attached volume — and, because this table has
> not been re-derived since 2026-09-10, they price the **pre-#13665
> `shared-cpu-2x` / `memory_mb = 4096`** shape. The `[[vm]]` block declares
> **`shared-cpu-4x` (4 cores) as of #14156** (the resize itself was the manual
> `fly scale vm` made under #13665), and that shape is ≈+\$1.4/mo more on
> either dated rate sheet (cores up, the RAM-above-preset line down as the
> preset's included RAM doubles) — `fly.toml`'s `[[vm]]` comment carries that
> derivation. Every figure below is therefore the 2-core basis, not today's
> declared box.
> These figures are kept so the *shape* of the cost argument (one machine ≈ half
> a two-machine fleet; RAM above the 512 MB preset dominates) stays reviewable.
> Fly's live prices differ by ~4 % on these line items (re-checked 2026-09-12:
> the 512 MB preset is ≈`$0.00000156/s · $0.0056/hr · $4.04/mo`, and the 4096 MB
> machine ≈`$0.00000857/s · $0.0309/hr · $22.22/mo`), so every monthly total here
> — including the two-machine figure and the ~\$21.40 references in §6.2/§6.3 —
> is **low**. The live
> [pricing page](https://fly.io/docs/about/pricing/) **is the source of truth;
> re-fetch it before making a spend decision.** (Re-fetched 2026-11-21 for the
> `[[vm]]` comment: \$2.19/mo per shared vCPU including 256 MB of RAM per vCPU,
> plus \$6.00/GB/mo beyond the preset. EVERY CPU/RAM line moved UP on that
> re-fetch — the 512 MB preset (2 vCPU) is now ≈\$4.38, *above* the \$4.04
> recorded here, and a 4096 MB two-core machine ≈\$25.38, well above the
> \$21.40 this table carries — so the monthly TOTALS below are low, and no CPU
> or RAM line should be read as directionally safe. (The volume and
> stopped-machine rates were NOT re-fetched on 2026-11-21; only the vCPU and
> RAM-above-preset rates were.) The only line that moves DOWN is
> RAM-above-preset on the SAME 4096 MB machine as cores rise, because the
> preset's INCLUDED RAM scales per vCPU (256 MB/core): 3.5 GB at 2 cores →
> 3.0 GB at 4 → −\$3.00, which is what makes the 2→4 step ≈+\$1.38 rather than
> +\$4.38. That is why the table is dated.)
>
> *Controller follow-up: re-fetch and re-derive this table (and the `fly.toml`
> COST comment, which carries the same snapshot) — flagged, not silently
> edited. #13665 moved the shape from 2 to 4 cores WITHOUT a re-fetch, so the
> table stays on its 2-core basis and is LABELLED as such below; re-pricing it
> is this follow-up's job, not the resize's.*

Fly list price at the snapshot date, region `iad`, as published on the
[pricing page](https://fly.io/docs/about/pricing/) (retrieved 2026-09-10):

| Item | Rate (approx., 2026-09-10) | Monthly (approx.) |
|---|---|---|
| `shared-cpu-2x` / 512 MB (preset base) | ~\$0.00000150/s · ~\$0.0054/hr | ~\$3.89 |
| + 3.5 GB RAM above the 512 MB preset (4096 MB total) | \$5/GB/30 days at this snapshot (2026-11-21 re-fetch: \$6.00/GB/mo) | +\$17.50 |
| **`shared-cpu-2x` / 4096 MB (this table's basis; pre-#13665 shape), running** | ~\$0.00000826/s · ~\$0.0297/hr | **~\$21.40** |
| Stopped machine | rootfs only | \$0.15 per GB/30 days |
| Volume storage (per volume, attached or not) | — | \$0.15/GB/mo |
| **Two-machine fleet (both warm, 4 GB each, 2-core basis)** | — | **~\$42.80** (+ volumes) |

The current volume's provisioned size is **not recorded in the repo** (verify
with `fly volumes list -a tortoise-y4mjjq`) — factor it in at \$0.15/GB/mo per
volume, and again for the second volume if §6.3 is ever executed.

### 6.6 The cheapest available redundancy: alert on the route, not the app

The one machine cannot be made redundant yet, and a failing check does not
restart it, so the highest-value cheap mitigation is a **route-level alert**: an
external probe of `https://api.premiselabs.co/health` every 30–60 s (Fly
Machines API / Uptime Kuma / the existing Telegram alerting used by the backup
sweep) that fires when the public endpoint fails for >2 consecutive probes.

The deploy workflow only probes at deploy time (`.github/workflows/deploy-hosted.yml`
"Post-deploy DB health verification"), so during #2850 nothing alerted for ~35 min while
the machine was locally healthy and serving. `fly checks list` and the presence
of `[PR01] no known healthy instances` in the proxy logs are the two signals
that would have caught it immediately.

### 6.7 Operator commands (read-only unless noted)

```bash
# Is the route healthy? (CHECKS column, per machine)
fly checks list -a tortoise-y4mjjq
fly machines list -a tortoise-y4mjjq

# What is the app's effective config vs fly.toml?
fly config show -a tortoise-y4mjjq | jq '.services[0] | {auto_stop_machines, auto_start_machines, min_machines_running}'

# How many volumes exist (must equal the machine count)?
fly volumes list -a tortoise-y4mjjq

# Is the app itself healthy (bypasses the proxy)?
fly ssh console -a tortoise-y4mjjq -C "python3 -c \"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=15).read())\""

# Last resort for a wedged machine (mutating — operator only):
fly machine restart <id> -a tortoise-y4mjjq
```

### 6.8 Residual risks / not verified in this change

- **Single machine remains a single point of failure** (host failure, deploy
  replacement, wedge). The explicit policy + TCP routing check remove the
  *avoidable* outage (a slow app de-registering the only machine), not the
  *structural* one.
- **Rolling deploys still replace the only machine** — there is a boot-length
  window with no healthy instance. `canary`/`bluegreen` cannot fix this while a
  volume is attached; only §6.3 can.
- **`/health` no longer spawns a DB probe per call** — superseded by the
  background health refresher (#2850 hosted, #2988 selfhost). Neither handler
  performs request-path I/O: `hosted_api`'s "#2850 (P0) … collects NO I/O and
  takes NO thread", and `selfhost`'s reads its DB verdict from the single-flight
  coordinator (`_HEALTH_PROBE.snapshot()`) and "submits nothing to any pool, and
  never waits on a worker". The `asyncio.to_thread` / `monitoring.probe_db` /
  `executor.shutdown(wait=False)` shape this bullet used to describe is gone.
  The probe now runs on the refresher, **off** the request path, which is also
  what lets it carry the projection cold-start allowance without making the
  deploy gate slow (#3243).
  **Residual — SELFHOST ONLY, do not conflate the two surfaces:** selfhost's
  `/health/ready` still awaits a real DB probe on the request path. Since
  **#3320** its DB leg carries its own derived allowance that fires well inside
  the client's 10 s socket read (and, measured from the leg's own start, before
  the 6.0 s outer bound — but SDK construction happens before the leg and is
  charged to the outer budget, not to this allowance), so the REUSED pool worker
  is released instead of
  being parked for the client's read timeout (10 s) — the pre-#3320 failure,
  where the outer bound (6.0 s) lost that race and a parked worker made a later,
  healthy request queue and answer 503, is **closed**. Two things remain true and
  are not fixed by it: the abandoned leg's own socket thread lives until ITS
  timeout — bounded in NUMBER OF LIVE LEG THREADS by the pool's width (8);
  outstanding legs (running + queued) are bounded by the width plus the pool's
  ``MAX_BACKLOG``, and past that the pool refuses, which fails closed. Not
  bounded in lifetime — a leg lives until its own socket gives up — and the
  0.5 s inner margin narrows the effective readiness budget from 6.0 s to 5.5 s,
  so a cold start landing in that window now reports not-ready by design. The
  HOSTED
  `/health/ready` does **not** share this: its bound (`DB_PROBE_HARD_TIMEOUT` =
  `PROBE_HARD_TIMEOUT`, 5.6 s) sits strictly above the probe's inner static bound
  (`PROBE_DB_TOTAL_TIMEOUT`, ~3.1 s), so its worker frees itself.
- **Nobody has replayed #2850 in staging.** The fix rests on the in-machine
  evidence and the code path, not on a reproduced failure (the issue's
  indicator list requires this).
- The `backup watcher` `UnboundLocalError` seen at boot during the incident is
  real and tracked separately (#2851) — it is not a topology issue.

### 6.9 Open questions to test in staging (highest value first)

These are **unverified** — deliberately documented rather than assumed. They are
the tests worth running in a throwaway/staging app before trusting this topology
or re-introducing service-level checks. Two items from the original list have
since been **determined** (deploy gating; the bind/auth design from #3062)
and are recorded at the end of this section instead of being left open.

1. **Does a failing check on a second `[[services]]` block de-register the
   machine for the *primary* service?** A machine can carry multiple
   `[[services]]` sections, each with its own checks. Fly documents that a
   failing service check removes the Machine from routing *for that service*,
   but it does **not** document whether de-registration is per-service or
   per-machine. If it is per-machine, adding a second service (or any future
   service-level check) could re-introduce the #2850 total outage through a side
   door. **This is the single highest-value staging test in this runbook.**
   Test: add a second `[[services]]` with a deliberately failing check, confirm
   traffic to the primary service continues, and confirm `fly checks list`
   reports the two checks independently. Until that is observed, treat
   "multiple service checks are independent" as an assumption.
2. **Is the 9090 listener bound on `0.0.0.0` and `/healthz` unauthenticated in
   the deployed image?** (This gated the **follow-up** PR that restored
   `[checks.loop_liveness]` — §6.0. It was **verified 2026-09-17**:
   `grep ':2382' /proc/net/tcp` → `00000000:2382`, and `http=200` from
   `/healthz`.) The bind-address and auth
   *design* concerns are resolved
   by **#3062**, not open. The listener serving 9090 in production is
   **`monitoring.start_health_listener`** (`_HealthzHandler`), added by #3062: it
   binds `0.0.0.0` by default (`HEALTHZ_BIND`, overridable via
   `TORTOISE_HEALTHZ_BIND`) and serves `/healthz` **unauthenticated by
   construction** — a separate handler from the Bearer-gated
   `monitoring._Handler`, exposing only the loop heartbeat. The older
   `monitoring.serve_health(port=9090, bind="127.0.0.1")` is **not** on this
   path: it is started only by the standalone CLI (`tortoise health-server`,
   `tortoise/__main__.py`), which the hosted app never invokes. The deployed-image
   verification was completed 2026-09-17: the 9090 port accepted a
   connection from inside the machine —
   `fly ssh console -a tortoise-y4mjjq -C "grep ':2382' /proc/net/tcp"`
   (observed a line whose local address is `00000000:2382` — i.e. `0.0.0.0:9090`,
   not the loopback-only `0100007F:2382`; `ss` is not in the image, `grep` and
   `/proc/net/tcp` are) — then a
   token-less request from inside the machine (observed 200).
3. **The `grace_period` clamp** — §6.4.1. The genuinely `flyd`-internal residual
   is **what status a check reports *during* grace_period**: if an undocumented
   server-side clamp exists, the effective window is shorter than configured.
   (A mid-boot failure only matters for a check that depends on the boot-time
   model load — a kernel TCP connect does not.) Run the §6.4.1 staging test —
   first failure at ≈60 s ⇒ a clamp exists; at ≈`grace_period` ⇒ none.

**Determined — no longer open questions:**

- **Does a failing top-level check block `fly deploy`? YES.**
  `WaitForHealthchecksToPass` (`internal/machine/leasable_machine.go`, called
  from `machines_deploymachinesapp.go`) counts `len(cfg.Checks)` *plus* service
  checks and then requires every reported check to pass; it does not consult
  `kind` and has no informational/readiness filter. So a top-level check is
  **routing-inert but deploy-gating**: it can never de-register the machine, and
  it *can* fail a deploy. That is why the check was **deferred to a follow-up**
  that merged only after #3062 was verified (§6.0) — #3447 landed it 2026-09-17.
- **Is the loopback/401-auth risk real for the hosted app?** No — **#3062
  resolves it** via `start_health_listener` / `TORTOISE_HEALTHZ_BIND` /
  `_HealthzHandler` (see #2 above). The earlier framing of
  `monitoring.serve_health(port=9090, bind="127.0.0.1")` and the Bearer-gated
  `monitoring._Handler` as production risks was wrong: neither is on the hosted
  9090 path.

## 6.10 Cold-start first contact — the session-auth JWKS fetch (#3284)

**Symptom.** The **first** session-authenticated request on a fresh process could
hang until a client gave up (a `000` / no answer), while `/health` stayed 200.
That pairing is the signature: the loop was fine, one request was waiting.

**Cause.** The Supabase JWKS fetch (`tortoise/session_auth.py`) was paid by the
first request instead of by the process, and its budget was not what it claimed.
`httpx.AsyncClient(timeout=5)` is **per phase** (connect/read/write/pool — a
20 s sum), not a 5 s total, and one request can pay **two** fetches (TTL refresh
\+ `kid`-miss refetch). The same lesson is already recorded on the control-plane
probe (`hosted_api.CONTROL_PLANE_PROBE_PHASES`).

**What changed (2026-09-16).**

- `TORTOISE_JWKS_TIMEOUT` is now a **hard total per fetch** (default 4 s),
  enforced by `asyncio.timeout` **outside** the `_fetch_jwks` seam, so it also
  covers DNS (which httpx's connect phase cannot cancel). Per-phase timeouts
  still narrow first, so a phase normally unwinds the client by itself. One
  request is bounded by `2 ×` that value.
- `_first_contact_prewarm` (lifespan startup half, **behind** the listener —
  never awaited before `yield`, per #2953) pre-pays the JWKS fetch and the
  control-plane probe in Supabase mode. Registry/self-host does neither. A
  failed warm-up deliberately does **not** arm the request-path cooldown (it
  would otherwise refuse every request for `TORTOISE_JWKS_COOLDOWN` after a
  single boot-time blip) — the first request makes its own bounded attempt,
  UNLESS the request-path cooldown is already armed (`_last_failure_at` is a
  module global, so it survives lifespans), in which case that request is
  answered from the cooldown with **no fetch**.
  An empty key set (`200 {"keys": []}`) is reported as its own outcome, not as
  a transport failure: it answers 401, not 503.
- Every session-auth **503 now carries `Retry-After`** (the remaining cooldown
  window) and a JSON body. `Retry-After` is listed in
  `Access-Control-Expose-Headers`, so the dashboard JS can read it (the header
  is not CORS-safelisted). A failure is actionable instead of looking like an
  outage.

**What is still not app-fixable.** A **zero-byte** 503 with `server: Fly/…` and
no body is generated by Fly's proxy *before the app sees the request*
(`error.message="… [PR01] no known healthy instances found …"`) — that was
\#3144, and it is a **de-registration** symptom, not a fetch symptom. The app
cannot attach a body or a `Retry-After` to it. The available lever is "the
machine is never de-registered for an app-level reason": the in-memory `/health`
(#3062) and the kernel-served TCP check (#3063). If you see the zero-byte shape,
check `flyctl machine status` (`Checks [0/1]`) and correlate with `PR01` in
`flyctl logs` — do not look for it in the app's own 503s.

## 6.11 MCP auth-plane 503 — the `Retry-After` contract (#3144 / #3812)

**Symptom.** An MCP client's startup connect to `/mcp` fails and the whole
session runs with **zero** Tortoise tools. Pi's `mcp-client` connects eagerly at
startup with a 15 s budget and **no retry**, so a single 503 during org
resolution is a silent loss of the entire tool surface — the client-visible
impact #3144 records.

**Cause.** `OrgResolutionMiddleware` (`tortoise/mcp_auth.py`) resolves the
bearer token against the control plane (Supabase) or the registry, and re-runs
that resolution whenever its per-token cache entry is older than **60 s** —
which is exactly the first request after an idle period. When the lookup raises
(cold / unreachable dependency), the middleware answers a JSON-RPC `503`
`ERR_REGISTRY` … which carried **no `Retry-After`**. A well-behaved client had
no instruction to back off and could not distinguish a recoverable dependency
outage from a hard outage.

**What changed.** The auth-plane 503 now carries `Retry-After` (integer seconds,
per RFC 7231 §7.1.3) from `TORTOISE_MCP_AUTH_RETRY_AFTER` (default `5`, clamped
to `1..3600`). The contract is **executed**, not asserted against source text:
`tests/test_mcp_http.py::TestAuthRetryAfterContract` drives the real mounted MCP
app through warm resolution → cache aged past the 60 s TTL (the idle state) → a
cold re-resolve that fails → asserts the 503's parseable `Retry-After` in a sane
range → heals the dependency and asserts the retry, after exactly the advertised
delay, **resolves** (not a mocked acknowledgement). Removing the header turns
that test red (#3812).

**Still not app-fixable.** The zero-byte shape in §6.10 is generated by Fly's
proxy before the app sees the request — the app cannot attach a header to it.
This section is the **app-side** half of the same objective for the hosted
tenant surface: the auth-plane 503 a connecting MCP client can actually
receive is retryable. (`StaticKeyMiddleware` — self-host `auth_mode="static"`
— also answers a 503 with no `Retry-After`; that is a deliberate fail-closed
*configuration* error, not a retryable dependency outage, and it is outside the
hosted `/mcp` connect path this section covers.)

## 7. Out-of-band availability watchdog (#2850)

The 2026-09-10 outage (~19:10–19:55 UTC, ~45 min) took `https://api.premiselabs.co`
fully down for its whole duration and **nobody was paged**. Sentry could not see it:
Sentry runs *inside* the process, so a machine that is alive-but-not-serving
raises no exception and reports nothing — the Fly proxy simply stops routing
(`[PR01] no known healthy instances found for route tcp/443`) and every public
request hangs until it times out. There is exactly ONE machine, so its
de-registration from routing *is* a total outage. This watchdog is the missing
observer: it runs on GitHub Actions — a different failure domain than Fly —
on a `*/5 * * * *` cron **intent** (measured delivery is ~15 min; see §7.5a).

- **Workflow:** `.github/workflows/availability-watchdog.yml` (schedule `*/5 * * * *` + `workflow_dispatch`)
- **Logic + limits:** `.github/scripts/availability-watchdog.sh`
- **Harness (CI: the `Availability watchdog state machine (#2850)` step of `ops-harnesses`):** `bash .github/scripts/availability-watchdog.test.sh`
- **Independent liveness check (#4573):** `.github/workflows/availability-liveness.yml` (its OWN schedule,
  `*/30`) + `.github/scripts/availability-liveness.sh`, harness `bash .github/scripts/availability-liveness.test.sh`
  (the `Availability pager liveness check (#4573)` step of the same CI job). It is a separate workflow on purpose — see §7.8a.

**Four production targets (#3628, #10892, #4377).** The watchdog drives FOUR
surfaces, as four steps of the same job: the Fly API probe (§7.1a), the
Cloudflare Pages auth surface probe (§7.1b), the served-request liveness
probe (§7.1c) and the readiness probe (§7.1d). They alert **independently** (each step runs even if another
failed) and each files its **own** incident, keyed by its own host label — no
two share an issue. Only the Fly API target is restartable; the auth target is
**hard-disarmed** from the restart leg because it has no Fly machine (§7.4), and
the liveness and readiness targets are hard-disarmed because they ARE that
machine — a second restart arm would spend `MAX_RESTARTS_PER_HOUR` twice on one
wedged machine.

> **The `PROD DOWN` path has never fired; `PROD DEGRADED` fired once.**
> `gh issue list --state all --search '"[monitor] PROD DOWN" in:title'` returns
> `[]`, but `"[monitor] PROD DEGRADED"` matches **#3637** (2026-09-16T07:34:59Z,
> now closed) — the only production exercise of the alerting machinery. There is
> **no `[monitor] DRILL` incident at all**, so the drill path (§7.7) has not been
> exercised and is *not* the proven route the production incident is. That makes
> it all the more important that `is_prod` is a **set membership** test rather
> than a boolean flag: an unrecognised URL must stay a DRILL, so a misconfigured
> or newly-added target can never arm self-heal against an unexpected host (fail
> closed).

### 7.1 What the probe checks

#### 7.1a The Fly API target (default)

`GET https://api.premiselabs.co/v1/organizations` with **no auth** — the real user
path (an authenticated API route served by the app), not just an open socket.
Unauthenticated, that route must answer **`401`** (`Missing session token`) —
verified in source: `tortoise/session_auth.py::verify_session_jwt` raises 401
with zero network I/O when the `Authorization` header is absent.

**What that does and does not prove:** liveness, and that this route still
exists and is served. It does **not** exercise authenticated traffic — an
auth-leg break that rejects every real token (JWKS/JWT misconfiguration, mass
suspension) answers `401` and therefore reads UP.

| Verdict | HTTP seen | Meaning |
|---|---|---|
| **UP** | `2xx`, `401`, `403`, `429` | The app answered. `401` is the expected no-auth answer; `429` means the app answered and is throttling us |
| **DOWN** | `000` (timeout / connection error) or `5xx` | No answer — the outage class |
| **UNEXPECTED** | anything else (`3xx`, `404`, …) | It answered, but not as expected — usually a bad deploy or a moved route, **not** a wedge |

A generous per-request timeout (25 s) plus 3 attempts ~10 s apart must all fail
before the run declares DOWN, so a single transient blip cannot fire an alarm.

#### 7.1b The Pages auth target (#3628)

The second step probes `GET https://app.premiselabs.co/auth/start`
(the `tortoise-dashboard` Pages project — the SESSION-BEARING origin; #4054 moved
the BFF there, so the marketing origin answers **404 by design**).
It exists because of the **#3616 sign-in outage** (~35 min):
only `/auth/start` revealed it. The other candidate routes stayed GREEN the
whole time — this is the trap to remember when tempted to probe something
cheaper:

| Route | Status during #3616 | Reads as |
|---|---|---|
| `/auth/start` | **503** `session_store_unavailable` | **DOWN/DEGRADED — the only revealing route** |
| `/welcome` | 302 | UP (a bare liveness probe is blind) |
| `/api/session` (anon) | 401 `not_signed_in` | UP — its missing-cookie branch precedes the binding check (`functions/api/session.ts`) |
| `/auth` | 200 | UP |

The auth target's UP contract is **narrower and stronger** than the API's:

| | Value | Why |
|---|---|---|
| `PROBE_EXPECT_STATUS` | `302` | A healthy `/auth/start` is a redirect, not a 200. The watchdog's built-in arms classify 3xx as UNEXPECTED, so **without this allow-list a healthy site would page** — the #1 way to get this wrong |
| `PROBE_REQUIRE_HEADER` | `code_challenge_method=s256` | Proof the PKCE flow row was actually written to D1. A 302 **without** it is an *answered-but-wrong* (UNEXPECTED → `PROD DEGRADED`) verdict, not an outage — “the site is up but nobody can sign in”, the entire lesson of #3616 |
| `PROBE_HOST_LABEL` | `app.premiselabs.co` | The **session-bearing origin** the probe actually hits (the BFF moved here in #4054/#4104). The incident **title is built from this label** and the dedupe is an **exact-title match**, so it must agree with the host actually probed; renaming it **orphans incidents filed under the old title** (closed by hand, not auto-resolved). Production targets must not share one label, or they fight over a single issue |

The allow-list replaces **only** the UP arms: `000`/`5xx` are checked **first**
and stay **DOWN** even if listed, and any other status stays **UNEXPECTED**. A
malformed allow-list therefore fails closed (a genuine outage still alerts,
never a silent disarm).

That 302 + `code_challenge_method=s256` contract is exactly what the deploy
gate already asserts (`tests/e2e/auth/test_bff_flow.py` — “expected redirect from
/auth/start” and “S256 only” in the `Location` header); the watchdog is the
**scheduled twin of the deploy gate**, pointed at the same tuple so the same
fault is caught after a deploy as well as during one (#3618 blocks deploying it,
this blocks living with it).

**Never restartable.** The auth surface has **no Fly machine** behind it; a `503`
there means a missing/renamed binding (D1/KV) or a Pages routing change, which
`flyctl machine restart` on the API app cannot repair and which would restart an
**unrelated service**. The auth URL is in the production set but **not** in the
restartable set; on a **DOWN** verdict the run log / incident body say
`disarmed:no_machine` explicitly (§7.4), while an answered-but-wrong
(**DEGRADED**) verdict logs `disarmed:unexpected` — the restart leg is off the
table either way.

#### 7.1c The served-request liveness target (#10892)

The third step probes `GET https://api.premiselabs.co/liveness`. It exists
because neither Fly check could see the outage: `servicecheck-00-tcp-8000` is a
kernel handshake (a hung app passes it) and `loop_liveness` reads the loop's own
last tick from a listener on **another thread**, so on 2026-11-04 `api.` was
unusable for ~2 h, and again for ~6 h the same day, while both read `passing`.
`/health` itself cannot be answered while the loop is blocked — nothing we RAN
bounded the **absence**.

| | Value | Why |
|---|---|---|
| `PROBE_EXPECT_STATUS` | `200` | Healthy is `200` and nothing else: `000`/`5xx` are DOWN (checked before the list), and an answered `404`/`3xx` is UNEXPECTED → `PROD DEGRADED`, which is the honest reading for a deploy that lacks the route |
| `PROBE_TIMEOUT_S` | `5` | **The bound IS the instrument.** The handler does no I/O of its own (one loop yield, one counter increment — no DB, no network), so 5 s cannot fire on a healthy origin while it does fire on the outage shape (measured 9–12 s to `000`, 45 s to the eventual 504). Do not widen it to the API probe's 25 s: that is the status-only probe this target replaces |
| `PROBE_HOST_LABEL` | `api.premiselabs.co (served request)` | Own dedupe key, so a green primary probe cannot close a red liveness incident |
| `HEARTBEAT_EMIT` | `0` | Exactly one step per job emits the rolling heartbeat (two writes seconds apart race GitHub's search index into a duplicate issue) |

**Machine-backed, but never restartable.** This surface is the **same Fly
machine** as the primary API probe, so its incident is disarmed from the restart
leg on purpose: each probe's incident issue is its own restart ledger, and a
second arm would let one wedged machine spend `MAX_RESTARTS_PER_HOUR` **twice**.
`disarmed:no_machine` here therefore does **NOT** mean "no machine" — check the
machine (`flyctl checks list`, `flyctl logs`, `flyctl machine list`) and
cross-check the primary API incident, and do **not** go looking for a Cloudflare
Pages deploy. The residual this bound accepts — a TRUE but duplicate DOWN page
during a machine restart or a deploy rollout, because this arm's 35 s tolerance
fires before the primary probe's 95 s budget — is stated under §7.8 Known
limits.

#### 7.1d The readiness target (#4377)

The fourth step probes `GET https://api.premiselabs.co/health/ready`. It exists
because the primary API probe's `401` is emitted before any I/O and `/liveness`
does no I/O of its own — so a dead FalkorDB data plane or Supabase control
plane between deploys stayed **GREEN**. `/health/ready` ANDs both planes and used
to be polled only by the deploy gate (`deploy-health-gate.sh` phase 3).

| | Value | Why |
|---|---|---|
| `PROBE_EXPECT_STATUS` | `200` | Healthy is `200` and nothing else: `000`/`5xx` are DOWN (a `503` is the not-ready answer — a plane is down), and an answered `404`/`3xx` is UNEXPECTED → `PROD DEGRADED` |
| `PROBE_TIMEOUT_S` | `15` | The server's declared worst case is 11.6 s (both plane coordinators run SEQUENTIALLY: `DB_PROBE_HARD_TIMEOUT` 5.6 s + `CONTROL_PLANE_HARD_TIMEOUT` 6.0 s; the deploy gate derives 13 s from the same constants). 15 s binds the whole two-plane call above it |
| `PROBE_HOST_LABEL` | `api.premiselabs.co (readiness)` | Own dedupe key, so a green primary/liveness probe cannot close a red readiness incident |
| `HEARTBEAT_EMIT` | `0` | Exactly one step per job emits the rolling heartbeat |

**Machine-backed, but never restartable.** Same Fly machine as the primary API
probe, which owns the restart arm (`MAX_RESTARTS_PER_HOUR` is per incident
ledger). `disarmed:no_machine` here likewise does **not** mean "no machine":
check the machine and the primary incident. The same accepted residual as §7.1c
applies — a restart or deploy rollout can page here before the primary probe's
95 s budget absorbs it.

### 7.2 How to read a failure

1. **The workflow run goes RED** — that is the alert (enable GitHub Actions
   notifications for this repo, or the failure is only visible in the UI).
2. **One GitHub issue** appears (or an existing one gets a comment):
   `[monitor] PROD DOWN — api.premiselabs.co is not answering the availability
   probe` (or `PROD DEGRADED` for the UNEXPECTED class), labelled `auto-filed`.
   Each of the **four** production targets files its **own** incident, titled by
   its own host — so read the title before you conclude anything about the API:

   | target | title host | what a DOWN means |
   |---|---|---|
   | API (default) | `api.premiselabs.co` | the API machine is not answering (§7.1a) |
   | Pages auth | `app.premiselabs.co` | the Pages auth surface is not answering (§7.1b) |
   | served-request liveness | `api.premiselabs.co (served request)` | the API accepts TCP but a request that must be **served** did not answer inside 5 s (§7.1c) |
   | readiness | `api.premiselabs.co (readiness)` | the app answers but a data/control plane is not ready (a `503`, or no answer inside 15 s) (§7.1d) |

   ⚠️ The liveness incident is the one that fires when the API's Fly checks are
   still green — that combination is the whole point of #10892, so do not dismiss
   it because `/health` answers. An external page (Telegram) also fires on the
   transition when the paging secrets are set.
3. The issue **body** is machine-managed and carries the verdict, the first
   observation time, the failing-run count, the raw probe evidence, and the
   self-healing state. Read it first; add human notes as **comments**.
4. The **first** line of the body is a state block:
   `<!-- watchdog-state kind=down first_failure_ts=… down_runs=… last_down_ts=… last_comment_ts=… cap_notified_ts=… ledger_state=… ledger_src=… escalate_state=… escalate_ts=… page_ok_ts=… reopen_ts=… restarts=… -->`.
   It drives the cooldown/velocity limits — do not hand-edit it. `restarts=`
   records restart **attempts** (a failed attempt still counts). The sustained
   window is additionally clamped to the issue's GitHub-assigned `created_at`,
   so editing `first_failure_ts` can delay a restart but never make one happen
   earlier than `SUSTAINED_DOWN_MINUTES` after the issue was created. A gap
   longer than `STALE_RESET_MINUTES` on an open, non-reopened incident is a
   delayed probe cadence and **preserves** the window (#10739); a
   human-reopened issue (`reopen_ts` acks the transition once), an unknown
   `last_down_ts`, or an unusable server-side `created_at` (fail closed) resets
   it to now. A recovery run clears `down_runs`, `last_down_ts` and `reopen_ts`
   in the body before closing (write-then-act) so a failed close leaves a stale
   clock disarmed, while `first_failure_ts` is preserved because the
   availability record derives a closed incident's outage start and day bucket
   from it; the `down_runs` reset means one failing probe after a recovery
   cannot satisfy the escalation run leg. The
   watchdog only ever adopts/mutates an issue authored by the GitHub Actions
   bot (`author:app/github-actions`) whose title is an **exact** match and whose
   body carries the watchdog marker line; a look-alike from any other account —
   or another workflow's bot issue whose title merely contains the marker terms
   — is ignored and a fresh machine issue is filed (see §7.8).

**One incident = one issue.** Repeats comment with an incremented count; the
issue is closed automatically with a `Recovered` comment when a probe answers
again. (This is the fix for the #2706 duplicate-issue failure mode.)

### 7.3 Manual restart (when you do not want to wait for the watchdog)

```bash
export FLY_API_TOKEN=...            # same token as GitHub secret FLY_API_TOKEN
flyctl machine list -a tortoise-y4mjjq          # state + checks (0/1 = unhealthy)
flyctl machine restart <machine-id> -a tortoise-y4mjjq
flyctl logs -a tortoise-y4mjjq                  # what it was doing
```

A restart is a **symptom fix**: the app takes ~60–90 s to boot, and the wedge
recurs while the root cause is live (#2850: a FalkorDB socket timeout blocks
the event loop; #2953: uvicorn binds the socket only after lifespan startup).
The watchdog does **not** know you restarted anything: it keys off its own
ledger, so a manual restart during the 20-minute cooldown window can still be
followed by an automated one if the next probe lands while the app is booting.

### 7.4 Self-healing and its limits

When DOWN is confirmed for a sustained period the watchdog restarts the Fly
machine itself, strictly rate limited so a database outage cannot become an
infinite restart loop (AWS automated-remediation guidance: cap the remediation
velocity and involve a human when the cap is hit).

| Limit | Default | Behaviour |
|---|---|---|
| `SUSTAINED_DOWN_MINUTES` | 10 | No restart until the service has been continuously down this long (≈3 failing runs / 2 probe intervals at the 5-min cron *intent*) |
| `SUSTAINED_MIN_RUNS` | `max(2, ceil(SUSTAINED_DOWN_MINUTES / 5))` (2 at the wired 10-minute value) | At least this many failing runs must have been OBSERVED. Guards a stale/reopened incident whose stored clock is old from authorising a restart. Raising `SUSTAINED_DOWN_MINUTES` raises this too |
| `RESTART_COOLDOWN_MINUTES` | 20 | Minimum gap between automated restarts |
| `MAX_RESTARTS_PER_HOUR` | 2 | Rolling-hour cap. On the next failure the watchdog **stops restarting** and comments/pages asking for a human (paged at most every `CAP_RENOTIFY_MINUTES`, default 60 — the same text can still reappear in routine comments every `COMMENT_THROTTLE_MINUTES`). Set it to **`0` to disable automated restarts entirely** (an operator kill switch: alerting continues, nothing restarts) |
| `COMMENT_THROTTLE_MINUTES` | 15 | Routine “still down” comments are throttled; the body count still increments every run |
| `STALE_RESET_MINUTES` | 45 | If no failing run has been seen for this long, an open **non-reopened** incident is treated as a delayed probe cadence: the sustained WINDOW is **preserved** so scheduler delays cannot disable self-heal (#10739). The window restarts for a human-reopened issue (`reopen_ts` acks it once), an unknown `last_down_ts`, or an unusable `created_at` (fail closed); the restart ledger is always **preserved** |
| `CONTROL_URL` | `https://www.google.com/generate_204` | Runner-side egress control (see below) |

Override them in the `env:` block of `availability-watchdog.yml`. The watchdog
restarts **only**: (a) on a DOWN verdict — never on UNEXPECTED, where a restart
cannot help; (b) when `PROBE_URL` is a **restartable member of the production
set** — an unrecognised URL is a drill and a drill automatically disarms the
restart leg, and a production URL that is **not** restartable (the Pages auth
surface — no Fly machine behind it, so a restart of the API app cannot repair a
missing binding and would restart an unrelated service) is hard disarmed
regardless of the failure class (`disarmed:no_machine` on a DOWN verdict,
`disarmed:unexpected` on a DEGRADED one); `no_machine` names the ARM, not the
absence of a machine: the Pages auth target has no Fly machine, while the
**served-request liveness** target IS the primary probe's machine and is
disarmed so one wedged machine cannot spend the hourly restart budget twice
(cross-check the primary incident for that one); (c) when the failure is
one a restart cannot fix — `classify_failure()` maps curl's exit code to a
class, and **DNS**
(6) and **TLS/certificate** (35, 51, 58–60, 66, 77, 80, 82–83, 90–91) failures
disarm the restart leg (`disarmed:unfixable`). The incident is still filed and
its body names the class and why nothing was restarted: restarting a machine
never repairs a resolver or an expired certificate, it only burns the budget.
Timeouts (28), connection-refused (7), and app-level 5xx stay restartable;
(d) when the previous incident's restart ledger cannot be read
(`disarmed:no_ledger` — fail closed, per above). Every run logs its verdict as
`restart decision: disarmed:<reason>` (or `restart decision: DOWN` on the armed
path); on the armed path the run also logs `restart outcome:
<go|wait_sustained|wait_runs|wait_cooldown|cap>`, which is the reason a restart
did **not** happen yet — so *why* a restart did not happen is in the run log
rather than inferred. (Both lines are needed: an armed-but-waiting run prints
`restart decision: DOWN`, so the mode line alone does not carry the reason.)
Three further safeguards worth knowing:

- **Write-then-act:** the attempt is recorded in the incident body *before*
  `flyctl` runs. If that write fails the restart does **not** happen — the body
  is the only cooldown/cap memory, so restarting without it could loop.
- **Attempts, not successes, are capped:** a failed `flyctl` call still counts
  against the hourly cap (the watchdog will not retry it on every run) and
  escalates to a human instead.
- **Runner-side egress control:** before ANY restart the watchdog probes
  `CONTROL_URL` (a known-good endpoint outside this app's failure domain). If
  that also fails, the verdict is **INCONCLUSIVE** — the incident is still
  recorded and alerted, but nothing is restarted, because a DNS/egress/proxy
  failure on the GitHub runner looks exactly like an app outage. No control
  probe, no disruptive action.
- **Write-then-act comments:** the body (including the comment-throttle stamp)
  is written BEFORE the comment, and the restart/escalation stamps before the
  restart/page. A failed state write therefore means **no restart, no page and
  no comment** (the run fails loudly) — that is what keeps a broken GitHub
  connection from turning into a notification loop.

### 7.5 Secrets

| Secret | Needed for | If missing |
|---|---|---|
| `FLY_API_TOKEN` | the automated restart of the **Fly API** target — **not** the Pages auth step, which is hard-disarmed regardless | **Already exists** (used by `deploy-hosted.yml`). If absent, the restart leg is skipped, the log says so, and the incident **body** (plus any comment that is not throttled away) names the secret — **alerting still works** |
| `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` | transition paging (**optional**) **and** the sustained-incident escalation leg (**required once an incident is sustained**) | A transition page is skipped with a log line. A **sustained** incident's escalation is **fail-closed**: the run FAILS with `escalation REQUIRED and NOT DELIVERED`, nothing is stamped as delivered, and the incident body records `escalate_state=failed` — a broken pager is never rendered as “all clear”. Every one of the four probe steps gets them at STEP level |
| `ESCALATION_CHAT_ID` | **optional** recipient override for the sustained-escalation leg only (restart / failed-restart / cap / INCONCLUSIVE pages keep going to `TELEGRAM_CHAT_ID`) | Defaults to `TELEGRAM_CHAT_ID`, so point it at an on-call group without moving any existing page |

`GITHUB_TOKEN` is supplied by Actions and needs `issues: write` (granted in the
workflow). A missing `GH_TOKEN` fails the run before probing — a monitor that
cannot file is a deaf monitor.

### 7.5a The sustained-incident escalation leg (#3887)

**Why it exists.** Before #3887 every page was **transition-based**: one page
when an incident was filed, and the only post-run-1 pages that **asked a human
to act** lived INSIDE the restart leg (`cap` / `heal_failed` / `no_egress`; the
`✅ RECOVERED` page is post-run-1 but ends the incident rather than asking for
anything). A sustained *answered-wrongly*
(`UNEXPECTED`) incident — the class a restart correctly declines — therefore
reached a human **once, then never again**. On 2026-09-16 `GET /v1/organizations`
answered 404 for **11 h 19 m**; one issue was filed, one page went out, and the
loss ended only when an unrelated deploy landed.

**What it does now.** When an incident (either verdict) has been failing for
`ESCALATE_SUSTAINED_MINUTES` **AND** for `ESCALATE_MIN_RUNS` observed failing
runs — **both** required — the watchdog pages a human, then reminds at most once
per `CAP_RENOTIFY_MINUTES` while it stays failing.

| Knob | Derived default | Meaning |
|---|---|---|
| `ESCALATE_ENABLED` | `1` | `0` is an operator **kill switch**: no sustained page, no stamp, logged loudly and stated in the incident body (a kill, never an “all clear”). **Wired in CI** — every probe step reads the repository variable `ESCALATE_ENABLED` (step-level, `vars.ESCALATE_ENABLED`), so the switch is usable *without editing the workflow*; an unset variable expands to empty, which is the enabled default. Only a **byte-exact** `0` disables escalation: a padded value (`" 0"`, `"0\n"`, a YAML block/folded scalar) warns and **keeps paging** |
| `ESCALATE_SUSTAINED_MINUTES` | `3 × SUSTAINED_DOWN_MINUTES` = **30** | Wall-clock floor for the SUSTAINED page. Derived from the (normalized) sustained pair, and **clamped UP to `SUSTAINED_DOWN_MINUTES`** if set below it: the human page must never fire before the automated action it escalates. (The clamp floor is the restart gate, not the derived 30 — an explicit value in `[SUSTAINED_DOWN_MINUTES, 30)` is honoured). **Not wired in CI** — a script default; to override it (or `ESCALATE_MIN_RUNS`) in CI you must add it to the probe step's `env:` (same caveat as `.env.example`) |
| `ESCALATE_MIN_RUNS` | `SUSTAINED_MIN_RUNS + 1` = **3** | Observed failing runs. One bad probe satisfies neither leg. **Not wired in CI** — a script default, overridable only by adding it to the probe step's `env:` |
| `CAP_RENOTIFY_MINUTES` (shared) | `60` | For this leg: the minimum gap between a **confirmed** human page and the next sustained page, **and** the reminder interval while an incident stays failing — so this leg cannot re-page inside a window a confirmed page already covered. **One-directional, and not “of any kind”:** the pre-existing `cap` / `INCONCLUSIVE` re-notify gates still throttle on their own `cap_notified_ts` **attempt** stamp, which a failed send also consumes — that divergence is #4575 |

**Recipient.** `ESCALATION_CHAT_ID` (default `TELEGRAM_CHAT_ID`) is the
SUSTAINED leg's recipient **only**. The pre-existing restart / failed-restart /
velocity-cap / INCONCLUSIVE pages keep going to `TELEGRAM_CHAT_ID`, so an
operator can point sustained pages at an on-call group **without moving any
existing page**. The public body and the run log carry the recipient **kind**
(`telegram-default` / `telegram-override`), never the id.

**Cadence, deliberately.** The probe's cron *intent* is 5 minutes, but its
**measured** delivery is ~96 runs/day — one run per ~**15 min** (see
`.github/scripts/availability-record.sh`). Three observed failing runs is
therefore ~2 probe intervals ≈ **30 min** at the measured cadence, so the run
leg and the 30-minute floor **bind together at ~30 min**; the range only extends
past that when runs are spaced slower than ~15 min (up to ~45 min at one run per
~22 min). Either way the first page lands **~30 min** into an 11-hour incident,
and over 11 h 19 m a recipient gets roughly **11–12** pages, not 135 — the
reminder is a **state**, not a per-run event.

**Fail-closed delivery.** A page is recorded as delivered only when the
HTTP request succeeded **and** Telegram's own `ok` field is `true` — the same
contract `tortoise/telegram_push.py` enforces. A 2xx with `ok:false` (a bad chat
id, a bot removed from the chat) is **not** delivery. On an undelivered
escalation the watchdog stamps nothing as delivered, records
`escalate_state=failed` in the body, fails the run naming the channel, and
**retries on the next run** — a failed page delivers nothing, so retrying is not
a page storm, and silence is the one outcome a pager must never produce.

**Wall-clock anchor (never muted, never zeroed).** The escalation window's
start is the incident's **server-side `created_at`**, *not* the body's
`first_failure_ts` — those two differ exactly when it matters. `first_failure_ts`
is resettable and forgeable in ways `created_at` is not:

- an **explicit recovery transition** (a human reopening a recovered issue,
signalled by GitHub's server-side `state_reason=reopened`) resets the restart
clock to *now*; and
- a hand-edited body can set `first_failure_ts` in the **future**, which would
mute the leg for as long as the clock is believed.

Both are therefore ignored by the escalation leg: `created_at` is authoritative,
and a **future** anchor (of either kind) is treated as untrustworthy and
**defers to the `ESCALATE_MIN_RUNS` run leg** rather than silencing the pager.
The same holds when `created_at` itself is **unusable** (no unforgeable start):
the wall-clock leg is likewise deferred to the run leg, and the page carries
**no age** rather than a 1970-derived one.
The restart leg now also preserves its sustained clock across a
**delayed cadence** (#10739) — a gap >`STALE_RESET_MINUTES` on an open,
non-reopened incident no longer resets it — while still resetting on an
explicit reopen, an unknown `last_down_ts`, or an unusable `created_at` (fail
closed) so a stale or reopened incident cannot authorise a restart before
`SUSTAINED_DOWN_MINUTES` of observed failure.
The **run leg** is what stops the anchor from paging a long-lived incident on
its *first* observed failing tick: both legs stay required.

**One deliberate non-adoption**, stated so a later reader does not tidy it away:

- **OVERRIDES: PagerDuty's “acknowledgment pauses further notifications.”**
  Not adopted: the incident body is on a **public** repo and this watchdog's own
  threat model treats it as human-editable, so an ack field would be a
  fail-**open** mute on the pager. A bounded reminder interval is used instead.

A second, related gap — the pager's OWN liveness — was never a deliberate
omission, and it is no longer a gap: a heartbeat / dead-man's-switch now exists
in §7.8a (#4573), on a channel independent of this leg's Telegram page.

### 7.6 When restarts do not help

The watchdog stops after `MAX_RESTARTS_PER_HOUR` and asks for a human — treat
that as “this is not a wedged process”. Four disarm reasons also land here
without the cap being reached, and all are named in the incident body and the
run log: **`disarmed:no_machine`** (a production surface whose restart leg is
disarmed — the **Pages auth** target on a **DOWN** verdict, where the repair is
the binding/route and there is nothing to restart, and the **served-request
liveness** target, which IS the primary probe's Fly machine: check the machine
and cross-check the primary incident, not a Pages deploy; the same target logs `disarmed:unexpected` on a DEGRADED
verdict, because a restart is off the table before the no-machine guard is even
reached),
**`disarmed:unfixable`** (a DNS or TLS/certificate failure — repair the
resolver or the certificate; a restart is not the fix), **`disarmed:no_ledger`**
(the prior incident's restart ledger could not be read), and
**`disarmed:corrupt_ledger`** (the ledger was read but not fully parseable —
fix `restarts=` in the issue the message names). The two ledger disarms fail
closed: the restart leg cannot prove the hourly budget, so nothing restarts,
and the fail-closed verdict is **durable**: it is persisted in the incident's
machine-readable state block, so the next run cannot silently arm with an
empty budget. The watchdog re-reads the named source issue on every subsequent
run and resumes automatically once its `restarts=` field parses again
(`disarmed:no_ledger` retries the previous-incident lookup instead — a source
that is found and valid is adopted, and a successful lookup that finds no other
incident means the budget really is empty):

1. `flyctl logs -a tortoise-y4mjjq` — look for `Timeout reading from socket`,
   `Failed to create index`, or a crash loop.
2. Check **FalkorDB Cloud** reachability itself (a dead/slow DB is the #2850
   root cause; the app cannot serve while the DB stalls).
3. Check what was **deployed** — a bad release can 5xx without the process
   being wedged; roll back with `fly deploy --image $(fly releases -a tortoise-y4mjjq --json | jq -r '.[1].ImageRef') -a tortoise-y4mjjq`.
4. If restarts are actively harmful (e.g. they lengthen the outage), use a real
   lever — a `probe_url` drill only disarms **that one run**, and the next
   scheduled run probes production again:
   - **Primary lever — stop restarts, keep alerting:** put
     `MAX_RESTARTS_PER_HOUR: '0'` in the workflow's `env:` via a PR/merge (the
     kill switch). It survives runs and leaves alerting intact.
   - **Stop the whole monitor:** `gh workflow disable availability-watchdog`
     (also stops alerting — you are now the monitor), then re-enable it.
   - **Do NOT delete the `FLY_API_TOKEN` secret** as a lever: `deploy-hosted.yml`
     requires it fail-closed (#1896), so the next deploy or rollback is blocked
     until it is re-set. (Removing it *does* disable the restart leg, but at the
     cost of the deploy pipeline.)
5. **This watchdog does not fix availability.** It is an observer plus a
   bounded restart. The durable fixes are #2850 (do not wedge on a DB stall)
   and #2953 (bind the socket before the startup DB sweep). Note also that the
   app runs on a **single machine** (see §7.8), so there is no failover to
   absorb a restart.

### 7.7 Drilling the watchdog

```bash
gh workflow run availability-watchdog -f probe_url=https://api.premiselabs.co/no-such-route
```

A non-production `probe_url` is a **drill**, and a drill gets its **own incident
identity** — it files/comments `[monitor] DRILL DOWN — <host> [DRILL]` (or
`DRILL DEGRADED`) with the `auto-filed` label, and it can never restart
production, mutate a production incident's state, or close one. Close the drill
issue afterwards.

Expect: a RED run and a `DRILL DEGRADED` issue — *filed* if none is open,
otherwise a **comment** (the first repeat comments immediately; further repeats
inside `COMMENT_THROTTLE_MINUTES` only bump the body count). A subsequent drill
run that reads **UP** comments `Recovered` on and closes the **drill** incident
(never a production one) — so drills do not accumulate, but do close the one
you opened.

To check the *paging* path, set the repo secrets (`gh secret set
TELEGRAM_BOT_TOKEN`) — a dispatched workflow uses the repository secrets, not
your shell environment. `gh workflow run` cannot pass them inline.

**The `PROD DOWN` path has never fired; `PROD DEGRADED` fired once (#3637,
2026-09-16T07:34:59Z)** — `gh issue list --state all --search '"[monitor] PROD
DOWN" in:title'` returns `[]`, and **no `[monitor] DRILL` incident exists**, so
the production DEGRADED incident is the only *proven* exercise of the alerting
machinery (§7, §7.7). Two consequences:

1. **Drill the drill before trusting a change.** A reverted/mis-wired
   `is_prod` set would make every production run a silent drill (no PROD page),
   and nothing in the live path would tell you — the drill is where you notice.
2. **Widening the production set must not let a drill arm self-heal.** The set
   (`PROD_PROBE_URLS`), the restartable set (`RESTARTABLE_PROBE_URLS`) and the
   machine-backed set (`FLY_MACHINE_PROBE_URLS`) are three SEPARATE sets; only
   exact members of the production set are PROD, and only exact members of the
   restartable set may restart. An unrecognised URL stays a
   DRILL with self-heal disarmed — never add a flag, never loosen this to a
   prefix/wildcard match, and never let a drill URL appear in either set.
   ⛔ **`FLY_MACHINE_PROBE_URLS` must be kept in step with `PROD_PROBE_URLS`.**
   It decides whether an incident body says "served by Cloudflare Pages" or
   "served by the same Fly machine". The ONLY production target it may omit is
   the auth probe (`/auth/start`, served by Pages); every other production
   target is machine-backed and must be listed. Omitting one does not degrade to
   a cautious message — the body then positively claims there is no Fly machine
   and sends on-call to check a Pages deploy during a machine outage, which is
   the #10892 misdirection itself.

**All four targets are probed on every run**, drills included: the auth,
liveness and readiness steps always use their production URLs and are
hard-disarmed from the restart leg — the auth one because it has no Fly machine
behind it, the liveness and readiness ones because they ARE that machine and a
second restart arm would spend `MAX_RESTARTS_PER_HOUR` twice on one wedged
machine (§6.4.2). Note the auth
probe is **not** side-effect-free — asserting the PKCE header means the GET must
reach `/auth/start`, which **writes an `auth_flows` row** (one per run). That row
used to leak: the table's only deletion paths ran on flow *completion*, which an
abandoned probe flow never reaches, so ~288 expired rows/day accumulated
(#3647). `/auth/start` and `/auth/link` now sweep their own expired rows on
write (`sweepExpiredFlows`, bounded per call and indexed on `expires_at`), which
holds the table to roughly one expiry window's worth of rows with no schedule of
its own. A drill therefore
exercises the API drill path while still alerting on a genuinely-down auth
surface.

### 7.8a The pager's own liveness — the heartbeat + independent check (#4573)

**Why it exists.** Everything above is fail-closed for a broken **channel**
(#3887): a sustained incident reaches a human, and an undelivered page is
durable (`escalate_state=failed`) and red. None of it can see a dead **monitor**.
Disable the workflow (`gh workflow disable availability-watchdog`), have GitHub
drop the schedule, or crash before the down path, and there is **no run at all**
— no escalation fires and the log is silent. “The pager is dead” then reads
exactly like “all clear”: the same fail-open class, one level up.

**Two halves, on different channels.** The canonical construction (a watchdog
heartbeat checked by something external to the monitored path) has two parts
here, and the load-bearing property is that the second does not travel the
channel the first verifies:

1. **The heartbeat** — `availability-watchdog.sh::emit_heartbeat()` writes a
   rolling record into **its own GitHub issue** (title
   `[OPS] availability-watchdog heartbeat (rolling)`, body marker
   `<!-- availability-watchdog-heartbeat -->`, fields `heartbeat_at=` /
   `heartbeat_epoch=` / `verdict=` / `host=` / `run=`). It is written on every
   **scheduled** run that reaches a verdict — **a `DOWN`/`DEGRADED` run
   included**, because a pager that is working during an incident is ALIVE
   (emitting only on green runs would page about the pager during every real
   outage). A `workflow_dispatch` run (a drill, a manual re-probe) does **not**
   stamp it: it proves the script works, not that the schedule delivers. The
   write is **best-effort and non-fatal** by design — the check is fail-closed on
   the read side, so a heartbeat that stops arriving IS the alarm; making the
   write fatal would only redden a green monitor.
2. **The check** — `.github/scripts/availability-liveness.sh`, run by its **own
   workflow on its own schedule**, reads that body and — when the record is
   older than the threshold, or absent on an established monitor — **files/updates
   a GitHub alert issue and fails the run**. That is a GitHub issue plus
   GitHub's own failure notification: it **never calls Telegram** and does not
   read the incident issue the Telegram leg is keyed on, so a dead Telegram bot
   cannot silence the check on Telegram. On recovery it closes the alert.

**Measured cadence, not cron intent.** The 5-minute cron delivers ~96 runs/day.
Re-measured for #4573 over the whole live population (the watchdog workflow was
created 2026-09-12T22:15 CDT, 2026-09-13T03:15Z) through 2026-09-27T08:55:32Z — 14.22 days, n=1377 scheduled runs:

| Statistic | Value |
|---|---|
| runs/day | **96.8** |
| mean inter-arrival | **14.88 min** (≈ the “~15 min” in §7.5a) |
| median · p90 · p95 · p99 | 11.9 · 23.9 · **28.6** · 53.8 min |
| **max gap** | **63.5 min** |
| gaps > 45 min | **15** |

⛔ **The mean is not the threshold basis.** `3 × 15 = 45 min` would have
**false-fired 15 times** in that 14.2-day window — GitHub drops and delays
scheduled runs under load, and a pager that cries wolf is the defect restated.
The default threshold is **`HEARTBEAT_MAX_AGE_MIN=90`** = 3 × the measured
**p95** (3 × 28.6 = 85.8, rounded up), which clears the observed max with ~40 %
headroom.

The knob is the repository variable `HEARTBEAT_MAX_AGE_MIN` (wired step-level in
`availability-liveness.yml`). It must be a **plain integer**: anything else
(`2h`, `-1`, `0.5`) is rejected with a warning and falls back to the measured
default. (This matters — those values all contain digits, so a naive
digit-stripping validator would turn `2h` into a 2-minute, always-alerting
bound.) A valid integer **below the measured p95 (~29 min)** is honoured but
warned, because it sits inside GitHub's own jitter; re-measure before lowering
it.

**Operator controls.** Two knobs, both wired step-level in the workflow from a
repository variable of the same name (so neither needs a workflow edit):

| Knob | Default | Meaning |
|---|---|---|
| `HEARTBEAT_ENABLED` | `1` | `0` (byte-exact only) is a **kill switch**: no heartbeat is recorded, which makes the liveness check alert **by design** — a silence is never an all-clear. Any other value (`true`, `yes`, `00`) is treated as `1` and warns, so a malformed value cannot choose the silent direction |
| `HEARTBEAT_MAX_AGE_MIN` | `90` | The staleness bound above. Validated strictly: only a plain integer of at most 6 digits inside `1..100000` is honoured — anything else (a unit like `2h`, a negative, a fraction, or a value beyond bash's integer range) warns and falls back to the measured default. The digit bound matters: an int-overflowing value makes bash's `[ -gt ]` error, which a condition reads as *false*, and the checker would then never alert |
| `HEARTBEAT_EMIT` | `1` | **Internal, not an operator knob.** A scheduled job runs the script once per probe step (API + auth); exactly ONE step emits (`availability-watchdog.yml` sets `HEARTBEAT_EMIT=0` on the auth step), so one job writes exactly one rolling record and cannot race the search index into a duplicate issue |

**Reading the alert.** The alert title is
`[OPS] availability-watchdog LIVENESS — no heartbeat`; its body carries
`reason=` (`heartbeat-too-old` / `no-heartbeat-record` /
`heartbeat-record-unreadable` / `heartbeat-record-unparseable`),
the observed age, and the threshold. Check, in order: (1) `gh workflow list --all`
— is `availability-watchdog` `active`? (2) `gh run list --workflow
availability-watchdog.yml --limit 20` — are scheduled runs arriving?
(3) the rolling heartbeat issue — does `heartbeat_at=` move? (4) if runs arrive
but the heartbeat does not, read the last run's `heartbeat:` log lines.

**Bootstrap, and the residual.** Before the monitor has ever run there is no
record; the checker reads the **liveness workflow's own `created_at`** — the age
of *this feature*, not of the watchdog workflow (created 2026-09-12T22:15 CDT,
2026-09-13T03:15Z, so keying on it would alarm from the moment this checker first ships
until the first heartbeat lands, a false page produced by the rollout meant to
prevent false pages). It does not alarm while the feature is younger than the
threshold (a fresh rollout has nothing to verify). An **unreadable** feature age
is treated as stale (fail closed), and so are an unreadable or unparseable
heartbeat. The residual this does **not** close:
an outage of GitHub Actions itself takes both halves out (the emitter and the
checker both run on Actions) — closing that needs an endpoint external to GitHub
(Dead Man's Snitch / OneUptime / promlabs' end-to-end watchdog pattern), which is
an external account and an owner decision, deliberately out of this scope and
tracked as **#5798**.

### 7.8 Known limits

- **Four probes, still narrow.** The API probe checks ONE route
  (`/v1/organizations`) and only its no-auth branch; the auth probe checks ONE
  route (`/auth/start`) and asserts 302 + the PKCE header; the liveness probe
  checks ONE route (`/liveness`) and asserts only that a request which does no
  I/O of its own returns `200` inside 5 s; the readiness probe checks ONE route
  (`/health/ready`) and asserts `200` (both planes ready) inside 15 s. An outage that leaves a probed route
  answering as expected while other routes fail reads as UP (green) — and so
  does an auth-leg break that rejects every *real* token (the probe sends none).
  Together they cover the paths where a silent outage is worst, not the whole
  surface.
- **The liveness arm's 35 s tolerance can file a TRUE but DUPLICATE page**
  during a machine restart (`fly.toml` `kill_timeout = 30` plus a cold boot) or
  a ~85 s deploy rollout (§6, cold boot): the primary API probe runs first and
  owns both, and its 95 s budget absorbs them while this arm's 3×5 s + 2×10 s =
  35 s does not, so it pages for a window in which nothing is serving. Left in on
  purpose — the alternative, a longer bound here, is exactly the status-only
  probe with a generous timeout this target replaces — and the two arms own
  separate incident titles, so the operator sees “one machine restarting” rather
  than a merged, unattributable alert. The same reasoning is stated beside the
  step in `.github/workflows/availability-watchdog.yml`.
- **A *total* runner-side network failure is INCONCLUSIVE, not DOWN** (the
  `CONTROL_URL` check) — **on the restartable Fly API target only.** The control
  probe is consulted inside the restart decision
  (its own `if ! control_ok` guard), so the hard-disarmed arms — the Pages
  auth surface, the served-request liveness surface and the readiness surface —
  never reach it: a total
  runner-side egress failure pages them as `PROD DOWN`/`PROD DEGRADED` (a TRUE
  alert about the runner, not the app), and the case is disambiguated by the
  primary probe's OWN verdict and by the run being RED. The control probe is not
  run there because the action it guards (a machine restart) cannot happen on a
  disarmed arm; #11401 tracks consulting it for every production arm. Alerting
  still fires; no restart is issued. The
  INCONCLUSIVE page is throttled to at most once per `CAP_RENOTIFY_MINUTES`,
  measured from its own **attempt** stamp — so an *undelivered* inconclusive
  page also consumes the window (pre-existing; #4575) — and the per-run record is
  the incident **body** plus the RED workflow run, so "no page this run" does not
  mean "no alert". Note the control can only detect a TOTAL egress failure: a
  failure affecting only the probe's own host (its DNS zone, a Cloudflare/ASN
  block on the runner IP) leaves the control green and still reads as DOWN.
- **A sustained incident whose STATE CANNOT BE WRITTEN gets no escalation page.**
  The escalation leg's idempotency stamp lives in the incident body, so on a
  path that deliberately refuses to rewrite that body — the corrupt-`restarts=`
  refusal, which refuses because rewriting would erase the ledger it cannot
  trust, plus the `search`/body-read/create/body-write failure exits — with the
  one exception recorded in the #9480 bullet below, where the recovery-path
  search was *rate limited* and the run stays GREEN by design) — the leg
  cannot run: without a durable stamp a send would repeat on every run. Those
  paths already end in a loud `fail` (and, on a first occurrence, a body
  explaining the refusal), and the corrupt-ledger message now says explicitly
  that **no escalation page was sent and why**, so the gap is named rather than
  silent. Independent liveness for the pager itself now exists — §7.8a, #4573.
- **A sustained incident observed through a FLAP gets no escalation page and
  advances no state — a recorded DECISION, not an open gap (#5021).** When a
  probe's verdict is UP but the recovery-confirmation probe fails while an
  incident is already open, the run leaves the incident open, advances **no**
  state, does **not** reach the escalation leg, and (since #5021) exits **RED**.
  Two separate reasons, stated separately because they are not the same:
  - **Why the state is not advanced — the restart gate.**
    `decide_escalation`'s RUN leg reads `STATE_DOWN_RUNS`, the same counter
    `decide_restart`'s run leg reads, and `normalize_escalation_knobs` enforces
    `ESCALATE_MIN_RUNS >= SUSTAINED_MIN_RUNS`. So any flap that **advanced**
    that counter to satisfy the pager's run leg would simultaneously satisfy the
    restart leg's run window, and the flap is a run whose first probe verdict
    was UP (`probe()` returns on the FIRST UP attempt, so at least one attempt
    answered — not necessarily all `PROBE_ATTEMPTS`). A self-heal restart of a
    service that was answering UP moments ago is what the restart gate exists to
    bound, so the flap advances nothing. The wall-clock leg is not moved here
    either: it is anchored on the incident's server-side `created_at`.
  - **Why `last_down_ts` is not advanced either — the wall-clock twin.** A
    flap's first probe answered UP, so it did not observe a failing run.
    `last_down_ts` records the last run that DID observe failure: it is the
    input the delayed-cadence check compares against `STALE_RESET_MINUTES`
    (#10739), so stamping it from a flap would record an UP-answering run as a
    failing one — exactly what the shared-counter argument forbids in the
    run-count dimension. (Under the old gap-reset rule, stamping it from a flap
    also held the restart window open; under #10739 a gap larger than
    `STALE_RESET_MINUTES` on an open, non-reopened incident **preserves** the
    window instead of resetting it, and a stale or flapping incident is kept
    from authorising an instant restart by the server-side `created_at` clamp
    and the `SUSTAINED_MIN_RUNS` observed-run floor.) So a flap advances neither
    `down_runs` nor `last_down_ts`.
  - **Why a page is not sent — scope, not impossibility.** Because
    `decide_escalation` is a pure function of **persisted** state, a page IS
    reachable from here without moving anything: when an incident has already
    accumulated `ESCALATE_MIN_RUNS` observed failing runs and is past its
    anchor, the leg can be run against the state the incident already holds and
    a page sent while persisting **only** `escalate_state`/`escalate_ts`/
    `page_ok_ts` — `decide_restart` reads none of those, so nothing is armed.
    That is a change to the **escalation state machine**, and the owner recorded
    on #5021 that it is consolidated under the one-incident-substrate refactor
    (tortoise **#5047**) and is *not an independent patch*; the mechanism and
    its proof are written up there. Residual that #5047 owns: a service that
    flaps from creation and never records a genuine DOWN run keeps `down_runs`
    below `ESCALATE_MIN_RUNS`, so its run leg is never satisfied and it does not
    page at all.
  - **What #5021 changed:** the run is no longer **GREEN**. The confirmation
    probe FAILED (a `DOWN` verdict exhausts all `PROBE_ATTEMPTS` attempts, while
    an `UNEXPECTED` verdict returns on its first attempt), and a run that
    observed a failure must not read as an all-clear — the same “green while
    down” rule the no-open-incident sibling already enforces. The message names
    the refusal and its reason, so “no page” is never read as “nothing to page
    about”.
  The convergent practice this refusal is argued against (`keep_firing_for`-style
  hysteresis: keep a flapping alert *firing* and throttle notifications rather
  than let it read as resolved) supports the state-preserving page — it says
  nothing about advancing a restart window — and is cited on #5047. A
  **cross-kind flap** is unchanged: `any_open` treats either kind as the standing
  alert, so this path files no new incident either, and the incident's kind can
  understate the observed failure until the next genuine DOWN/DEGRADED run.
- **A GREEN run can leave an incident OPEN — the rate-limited recovery search
  (#9480).** When the service has been confirmed **UP** (the primary probe plus
  every `RECOVERY_CONFIRM_PROBES` confirmation returned UP) and the *search* that
  finds our own open incident is rejected by GitHub with a **secondary rate
  limit** (`rate limit` / `too many requests` / `abuse detection`), the recovery
  pass **cannot** verify or close the incident. It therefore leaves it OPEN — the
  safe state, since the next pass that can search closes it — logs a `RATE
  LIMITED` warning, **does not** page, **does not** restart, and **exits 0**. So a
  GREEN `probe` run no longer implies "nothing is open": for as long as the
  throttle persists (a `*/5` schedule with ~15 min measured delivery) the
  incident stays open on a green run and nothing pages. That is a deliberate
  trade, not an oversight: not closing already leaves it open, so a RED run adds
  no safety — it only adds a false *outage* report on a service that was just
  measured UP, and it fires exactly when our own request rate is highest (a
  secondary limit is a function of OUR traffic — the same pressure that moved the
  open-PR surface to REST, #9402). The carve-out is **narrow**: every other
  search error (`401`, `5xx`, `404`, malformed body) still reaches a loud `fail`
  and `exit 1`, because a monitor that cannot read its own state is broken even
  when the service is up. Both directions are pinned by harness cases
  46b/46c/46d.
  Read the run log for `RATE LIMITED` before treating a green run as "no
  incident": the incident body is the source of truth, not the run colour.
- **This leg covers the PAGER, not the MONITOR.** If the workflow is disabled,
  the schedule is dropped, or the job never reaches the failing path, no
  escalation can fire and there is no run log to read — “the pager is dead” then
  looks exactly like “all clear”. That is the dead-man's-switch surface, and it
  is now covered by the heartbeat + independent check in §7.8a (#4573).
- **The dedupe search is a loose `in:title` term match**, not an exact phrase,
  **and an adopted item must clear three checks**: the search is constrained to
  `author:app/github-actions`; the returned item's `user.login` must be the
  RESERVED `github-actions[bot]` (not merely `user.type == "Bot"`, which also
  admits `renovate[bot]`/`dependabot[bot]`); its title must be an EXACT match;
  and its body must carry the watchdog's own marker line
  (`<!-- availability-watchdog-state -->`), which no other producer emits. On a
  public repo an unrelated account — or another workflow's bot issue whose title
  merely contains the marker's terms — is **never** adopted, patched, commented
  on or closed: the watchdog treats it as "no incident" and files its own fresh
  issue. Because the author is GitHub-assigned and cannot be chosen or forged by
  the issue creator, a look-alike filed by any other account is never a match.
- **Truth is derived from the incident body**, which is human-editable, **plus
  a server-side anchor the body cannot forge.** The sustained window is clamped
  to the incident issue's GitHub-assigned `created_at`, so a hand-edited
  `first_failure_ts` (or a missing/`0` `last_down_ts`, which resets the
  sustained window instead of being read as "just now") can **delay** a
  restart, but cannot authorise one before the issue has actually existed for
  `SUSTAINED_DOWN_MINUTES`. Scalars and the restart ledger are sanitised. A gap
  larger than `STALE_RESET_MINUTES` (default 45) on an open, non-reopened
  incident is a **delayed cadence**: the sustained window is **preserved**
  (#10739) without clearing the restart ledger. The window resets to `now`
  for a human-reopened issue (`state_reason=reopened`, acked once via
  `reopen_ts`), an unknown `last_down_ts`, or an unusable server-side
  `created_at` (fail closed). A recovery run clears `down_runs`, `last_down_ts`
  and `reopen_ts` before closing (write-then-act) so a failed close cannot leave
  a stale clock; `first_failure_ts` is preserved for the availability record
  and the `down_runs` reset means one failing probe after a recovery cannot
  page. The
  **escalation** leg does not
  rest on that clock: its wall-clock anchor is the same server-side
  `created_at`, and a **future** `first_failure_ts` is untrustworthy and defers
  to the `ESCALATE_MIN_RUNS` run leg — so neither a delayed cadence nor a
  forged future stamp can zero or mute the pager (§7.5a).
- **The cooldown and the hourly cap are still read from the body's
  `restarts=` ledger**, so their integrity rests on the bot-only write access
  to the incident issue — a human edit to `restarts=` can weaken them. That is
  why the ledger is **fail-closed**: a `restarts=` value that is present but
  not fully parseable (`abc`, a >12-digit stamp) makes the run refuse to
  restart outright rather than silently dropping the unreadable entry. Prefer
  the `MAX_RESTARTS_PER_HOUR=0` kill switch over editing the ledger.
- **A failed state write is fatal** (the run fails) because the body is the
  only cooldown/cap memory — expect a RED run whose log says the state write
  failed, with no restart. The same applies to a failed body READ (never
  treated as “no state”, which would erase the ledger) and to the cap's
  escalation stamp (no page is sent until the stamp is durable).
- **A DOWN↔DEGRADED flip can leave two open incidents** (one of each kind) for
  a single outage; recovery closes both. Rare, but do not assume the second
  issue is a new outage.
- **Flapping** (UP→DOWN→UP within minutes) keeps an open incident open
  (recovery needs a confirmation probe) but does churn comments. That
  unconfirmed-recovery run exits **RED**, not green (#5021): the confirmation
  probe failed a full `PROBE_ATTEMPTS` cycle, and a run that observed a full
  failure must not read as an all-clear. The open incident is still the standing
  alert, and **no escalation page** is sent for it on this path — see the flap
  entry in §7.8 for why that refusal is deliberate (it is the restart gate).
  A flap advances **no** failing-run state, so it moves neither clock. The
  restart window itself runs from `STATE_FIRST_FAILURE_TS`; `last_down_ts` is
  only the staleness input. Because a flap does not stamp `last_down_ts`, the
  gap since the last recorded failing run keeps growing through a flap; once it
  exceeds `STALE_RESET_MINUTES` on the still-open, non-reopened incident the
  delayed-cadence branch **preserves** the window (#10739) rather than resetting
  it. An explicit reopen (`reopen_ts`) or an unknown `last_down_ts` still resets
  the window. A flap that recovers long enough to close the incident starts a
  fresh sustained clock, but the restart budget is **shared across incidents**
  and does not reset (next bullet). If a flap is seen with NO incident open, the
  watchdog files one for the observed failure rather than reporting a green run.
- **The restart ledger is cross-incident.** Recovery closes the incident, so a
  naive per-incident budget would let a flapping service (recovers ≥1 probe,
  then fails ≥10 min again) draw a fresh `MAX_RESTARTS_PER_HOUR` allowance every
  cycle, exceeding the cap *globally* while never exceeding it within one
  incident. Instead, when a new incident is filed the watchdog **seeds its
  ledger from the still-in-window stamps** of the most recent machine-authored
  incident — open *or* closed — via `recent_restart_ledger()`. The rolling-hour
  cap therefore holds across incident boundaries. If that prior ledger cannot
  be read, the restart leg is **disarmed** (`disarmed:no_ledger`) rather than
  restarting without a provable budget; alerting is unaffected. The disarm is
  **durable**: a sentinel (`ledger_state=`/`ledger_src=`) is written into the
  incident's state block, so the next run keeps failing closed instead of
  adopting the freshly-opened incident with an empty ledger (which would erase
  the cap stamps the prior incident carried). Each run retries the lookup and
  clears the sentinel only when the source ledger parses again.
- **GitHub scheduled workflows can be delayed** under platform load, and GitHub
  **disables** schedules after ~60 days of repo inactivity — a missing run looks
  like silence. After any long quiet period, dispatch the workflow once to
  confirm the schedule is still enabled — but note that a **blank or production
  `probe_url` is a full PRODUCTION run with self-healing ARMED**: it re-probes
  production and can restart it. Only a non-production value is a drill. To
  check the schedule without touching production, first set `MAX_RESTARTS_PER_HOUR: '0'`
  (or accept that a down service may be restarted).
- If a human closes the incident issue mid-outage, the next run files a fresh
  issue and the sustained/velocity clock restarts (documented, accepted).
- The dedupe search API is eventually consistent; a ~15-min cadence makes
  that immaterial.
- Only one machine exists, so any restart is a (multi-minute) outage by itself
  — there is no failover. A restart is therefore always the *last* automated
  resort, gated on a trustworthy verdict (see the egress control).

### 7.9 External integration monitors (#4377)

`.github/workflows/external-monitors.yml` (daily `37 6 * * *` + manual
`workflow_dispatch`) runs two side-effect-free probes that no CI lane observes,
the other half of #4367 (drift with no code change is a monitor's job):

| job | what it asserts | red means |
|---|---|---|
| `email-key` | `GET https://api.resend.com/domains` with the hosted `RESEND_API_KEY` answers 2xx, or 401 `restricted_api_key` (the key is recorded sending-restricted, `docs/scoping-310-stripe-billing.md` 2026-08-08, and Resend answers that for a VALID sending key on a management endpoint); sends NO email; prints no key material | the key is missing or refused — a revoked key would otherwise only show up as a swallowed warning when a real send fails (`tortoise/email_notify.py`) |
| `blog` | the deployed public contract on `https://premiselabs.co`: site root, blog SSR index, an article from the index (JSON-LD), RSS feed, blog sitemap, and the sitemap `robots.txt` advertises | the public site/blog drifted between deploys (cert/DNS/purge/SSR) — `verify-blog` runs only on a deploy and is `continue-on-error: true` |

- **Script:** `.github/scripts/external-monitors.py` (stdlib only; metadata-only
  output; `--attempts 2 --sleep 10` by default).
- **Signal:** a failing job is RED and its failure arm files/updates ONE issue
  per monitor through `auto-file-issue.sh` (`email-key-monitor: …` /
  `blog-monitor: …`, stable title as the dedupe key); a green run closes the
  ledger. `workflow_dispatch` re-runs both against production.
- **Not probed here:** the LLM provider key — the no-provider `200` is a
  deliberate owner ruling (#3892, §4.6) and its failure path is a chosen `200`;
  Stripe route/price/webhook drift is also not covered by this workflow.

## 8. Deploy Gates — the `SKIP_*` bypass convention and the Fly secret-provenance gate (#4126)

`deploy-hosted.yml` runs a set of **fail-closed deploy gates**: migration drift
(#1095), Fly machine orphan/crash-loop (#1896), Fly secret provenance (#4126),
pack-catalog smoke (#1929), and post-release DB health (#1719 — since #4538 it
runs in its own `post-deploy-verify` job and does not colour the deploy job; its
phase contract — the weaker predicate informs, the strongest decides — is §8.5).
Some can be bypassed for an incident-fix deploy, and `SKIP_FLY_SECRET_PROVENANCE`
also carries a `fly-toml-env` route-(b) transition (§8.4 step 4) — and **a
*persistent* bypass is an incident-window state, not a setting.** **Not every
gate is bypassable:** the
migration-drift gate has no `if:` guard and no `SKIP_` lane by design (the #1001
P0 recurred while a migration was missing from prod, so a missing token or an
error must fail the deploy).

### 8.1 The Fly secret-provenance gate (#4126)

**What it checks.** Every name returned by `flyctl secrets list -a tortoise-y4mjjq`
must have a declared *managing source* in version control. A name that exists
only on Fly is drift by construction: it survives every deploy unversioned,
nobody can rotate it from GitHub, and CI cannot see it. This gate exists because
that exact state shipped an outage: `TORTOISE_SESSION_LLM_MODEL` and
`OPENROUTER_API_KEY` were hand-set on Fly, the deployed key 403'd on every
extraction call, and production answered `200` with `extracted: 0` for 50/50
sessions — invisible to every other gate, because a name no file mentions cannot
be compared against anything.

- **Declared inventory (the contract):** `.github/scripts/fly-managed-secrets.txt`
  — every Fly secret, with its managing source, the entry format, and each
  token's constraints. **That file is authoritative for the grammar; the token
  table below is a one-line orientation only, not the contract.**
- **Checker:** `.github/scripts/check-fly-secret-drift.py` — in production it
  reads the live list via `flyctl secrets list --app <app> --json` (the
  `FLY_SECRETS_FILE` seam is what makes the test suite hermetic; tests:
  `tests/test_fly_secret_drift.py`).
- **Workflow step:** `Check Fly secret provenance (fail-closed)`. It runs before
  the migration-drift gate so its output is visible on every deploy attempt, not
  only on one that gets as far as Fly.

The source tokens are:

| Token | Meaning |
|---|---|
| `gh-secret:<GH_NAME>` | propagated by the workflow from the GitHub Actions secret `<GH_NAME>` (not always the same name — e.g. `GITHUB_CLIENT_ID` ← `GH_CLIENT_ID`) |
| `workflow` | set by the workflow from non-secret context (`${GITHUB_SHA}`, a composed feature flag) |
| `fly-toml-env` | applied from `fly.toml` `[env]` — versioned, and the deploy applies it. The gate **fails while a Fly secret of the same name still exists** (a Fly secret SHADOWS `[env]`, so the versioned value is not what the app reads): that is the route-(b) transition, not drift — §8.4 step 4 is the order that completes it |
| `fly-only:<issue-ref>` | a **deliberately** out-of-band secret; the named issue carries the recorded decision (§8.3) |

A bare `unmanaged` entry — present on Fly with no declared source — **FAILS the
gate**. It names the #4126 defect precisely, not debt to be recorded.

**The machine side (the second half of #4568).** The gate above checks the
*manifest* against the Fly **secret list** and `fly.toml` `[env]` — build-time
surfaces. That is not the same question as *"does the machine that is actually
running carry the declared value?"*, and for a while nothing asked it: a declared
`fly-toml-env` value the machine did not have passed every gate there was. It cost
~5 h of `TORTOISE_MANUAL_LINKING_ENABLED` being absent — `is_truthy(None)` →
`_linking_available()` False, a product flag off — with no way for the operator to
learn that the value they applied was not the value the machine ran.

`.github/scripts/check-fly-machine-env.py` now asserts it, **post-release**, in
`post-deploy-verify`: for every `fly-toml-env` name, each **active** machine's
`config.env` must carry that name with the value `fly.toml` `[env]` declares. An
absent or divergent name **exits 1 and names both the variable and the machine**;
a could-not-determine (API error, malformed shape, missing token, **zero active
machines**, **no `fly-toml-env` names declared**) **exits 2 and is never
bypassable** — "nothing was compared" is not a pass in either direction. A
failure here means *the release is live and its env is wrong*, never "the
deploy failed" (there is no rollback) — the same posture as the DB health step
(§8.5). The two gates are complementary and neither replaces the other: a perfect
manifest can coexist with a machine running something else. Tests:
`tests/test_fly_machine_env.py`.

**Fail-closed, and the two exit classes.** Exit 1 = undeclared or stale
declarations (the actionable incident-time class). Exit 2 = the gate *could not
determine state* (missing/empty secret list, unparsable manifest, PyYAML
provisioning failure, an unreadable `fly-only:` ref) — **exit 2 can NEVER be
bypassed** and always blocks the deploy. A `gh-secret:X` declaration also needs
its matching probe line in the workflow's `GH_SECRETS_PRESENT` block: no CI
token can list repository secrets, so the run states which ones it carries, and
a forgotten line FAILS the deploy for that name rather than passing it.

#### The mitigation ledger — a deliberate ABSENCE (#11122)

The manifest says what the deploy **manages**. `.github/scripts/fly-secret-mitigations.txt`
says what it must **not** manage, for now, on purpose: a secret an operator
removed as the live mitigation for an incident must survive the next deploy.

Why it exists, measured: on 2026-11-05/06 `SENTRY_DSN` was unset on
`tortoise-y4mjjq` as the mitigation for #11092's source-context serialization
storm (with it absent `/health` answered in 0.25–1.07 s; with it present three
`py-spy dump`s showed the MainThread parked inside `sentry_sdk`). Deploys
`42117073101` (23:13) and `42135045025` (`deploy-api` completed 01:04) **each put
it back**, on builds
(`46ea687dc`, `c3af2d0188`) that provably did not contain the fix — because the
sync step asserts a desired state and cannot distinguish *unconfigured* from
*deliberately removed 40 minutes ago*. It is the stale-flag pattern: a record of
a past state applied as a measurement of the present, and it **inverts** the
mitigation's logic — the more often we deploy, the faster the mitigation is
undone.

- **Declared inventory:** `.github/scripts/fly-secret-mitigations.txt`
  (`<NAME> owner=<owner> expires=<YYYY-MM-DD> reason=<why>`) — its header is the
  authoritative grammar; this is orientation.
- **Enforced at SYNC time, in the workflow — in the ENVIRONMENT, before the
  payload is composed.** The `Set all app secrets on Fly.io` step reads the ledger
  at the TOP of its `run:` body, blanks every ledgered name in the environment, and
  then removes any survivor from the `flyctl secrets set` argv at the tail.
  **This is the load-bearing half**, and it is deliberately *not* the gate: an
  exception that only quiets a gate is a **false exception** — the measured Argo CD
  trap, where `spec.ignoreDifferences` suppresses the difference during comparison
  while the sync still applies the desired value, so `RespectIgnoreDifferences=true`
  is required for the exception to exist at all. Here the write is `flyctl secrets
  set`, so that is where the filter lives.
- **The ordering is part of the contract, not style.** A tail-only filter is not
  enough: the payload COMPOSES from the environment — `BACKUP_SWEEP_ENABLED` only
  when a conjunction of nine secrets is present, and the `::warning::` emitted when
  `OPENROUTER_API_KEY` is unset — so filtering the finished argv left both computed
  from the unfiltered values. (The versioned model default is selected by
  `TORTOISE_SESSION_LLM_MODEL`, not by the key; it is the WARNING that a tail-only
  filter suppressed.) A ledger entry for
  `TORTOISE_BACKUP_KEY` then shipped `BACKUP_SWEEP_ENABLED=true` in the same argv
  that omitted the key, and the app booted into a `ConfigError` asserting an
  invariant that payload had just broken (the sweep and the staleness watcher start
  disabled, with only a warning). Blanking the name in the environment first makes
  every downstream `[ -n ]`, conjunction and default observe the deliberate absence.
  The tail pass stays as the belt — it is load-bearing for a **renamed pair**
  (`GITHUB_CLIENT_ID` ← `GH_CLIENT_ID`, `SUPABASE_SERVICE_ROLE_KEY` ←
  `SUPABASE_SERVICE_KEY`; the manifest's header documents the class), where blanking
  the Fly name does not blank the differently-named SOURCE the compose line reads.
  ⛔ Stated residual: for a renamed pair the **sibling** names a compose guard emits
  are still staged, and a guard that READS the source still sees it present, so its
  warning does not fire. The recorded name is still never staged — only that warning
  is out of reach.
- **`[env]` placeholders do not block an entry; a `[env]` VALUE does.** `fly.toml`
  carries five `[env] = ""` placeholders (`TORTOISE_BACKUP_KEY`, `R2_*`) purely to
  document the names; a Fly secret shadows `[env]`, so with the secret absent the app
  reads the empty string — which IS the deliberate absence. Only a non-empty `[env]`
  value is a second delivery path, and that is what `LEDGER NOT HONOURED` refuses. So
  the most likely incident mitigations (unset the backup key, unset an R2 credential)
  are recordable.
- **A ledger entry that empties a DERIVED name is reported, not called stale.** A
  member of the `BACKUP_SWEEP_ENABLED` conjunction is ledgered → the conjunction goes
  false → that name is never assigned. It is declared `workflow`, so the stale-
  declaration arm would have demanded "declare the managing source … or manage it from
  deploy-hosted.yml", and the only reading of that remedy is to make the assignment
  unconditional — destroying the fail-closed default. The gate instead classifies the
  same payload against an EMPTY ledger and reports the name as `LEDGER-EMPTIED`.
  ⛔ **Unless the derived flag is already LIVE on Fly.** `flyctl secrets set` is
  ADDITIVE, so omitting a name does not clear the value already there: a persisted
  `BACKUP_SWEEP_ENABLED=true` survives the omission, the app boots
  enabled-with-missing-secrets, and the sweep plus the staleness watcher start
  disabled. That is not "the mitigation working", so it is reported as
  `MITIGATION NOT IN EFFECT` (exit 1) with the one-command remedy — unset the flag on
  Fly so the fail-closed value is what the next boot reads. The same arm fires when a
  **non-empty `fly.toml [env]` value** supplies the name — that path applies whatever
  the secret list says, so the omission is equally not in effect.
- **The gate's half is the reverse check**, so the two cannot rot apart: a ledger
  entry the payload still carries is `LEDGER NOT HONOURED` (dropping the filter
  would otherwise re-arm every mitigation while the ledger kept reading as a
  decision). ⛔ **Its bound, stated rather than implied:** it proves the name does not
  reach the `flyctl secrets set` **argv**. The environment-blanking half — that derived
  values were composed from the deliberate absence — is enforced by the block's
  POSITION, and pinned by
  `tests/test_fly_secret_drift.py::test_the_ledger_ENVIRONMENT_block_precedes_the_payload_composition`,
  not by this gate. A reordering that kept the argv clean would pass the gate. It also fails an entry whose name is **live on Fly** (`MITIGATION
  NOT IN EFFECT` — the entry is a false record *and* it freezes that secret's
  rotation) and an **expired** entry (`MITIGATION LAPSED`).
- **Exit classes.** Exit 2 (never bypassable): the ledger is missing, malformed,
  **indented / carrying a line-break character the sync filter does not split on**,
  duplicates a name, names a name the manifest does not declare, names a
  non-`gh-secret:` source, names one of the app's **mandatory** secrets — seven,
  per `MANDATORY_FLY_SECRETS` in the checker: `FASTAPI_INTERNAL_KEY`,
  `TORTOISE_SECRET_PEPPER`, `FALKORDB_CLOUD_URI`, `STRIPE_SECRET_KEY`,
  `STRIPE_WEBHOOK_SECRET`, plus `SUPABASE_ACCESS_TOKEN` and `FLY_API_TOKEN`, which
  the manifest-declaration rule refuses first because they are never Fly secrets
  (removing any of them is an outage, not a mitigation) —
  names a Fly variable `fly.toml [env]` assigns a **NON-EMPTY** value (the deploy
  would apply that value whatever the secret list says; an `[env] = ""` placeholder
  does not block, because a Fly secret shadows it), **or records a name the deploy's
  payload still stages (`LEDGER NOT HONOURED`)**. Exit 1 (incident-bypassable): expired,
  or not in effect because the name is on Fly.
  ⛔ `LEDGER NOT HONOURED` is exit 2 on purpose, and it is the one distinction in
  this block that matters operationally: exit 1 is the `skip-fly-secret-provenance`
  lane, so putting a broken sync filter there would let an operator arming that
  bypass for an unrelated stale declaration re-stage every mitigated secret —
  silently, because the bypass report speaks only about declarations.
- **The window is real.** The filter knows a name only once the entry has **merged**:
  between the `flyctl secrets unset` and the merge, a push to `main` re-stages the
  secret from its GitHub secret, which is #11122 verbatim. Land the entry in the same
  window and hold deploys to `main` until it merges. The reverse order is not a fix
  either — an entry for a name still on Fly fails the deploy
  (`MITIGATION NOT IN EFFECT`).
- **A failed run can leave a PENDING stage — seen by the NEXT run, not prevented.**
  The sync step uses `flyctl secrets set --stage`, which writes the vault and defers
  the Machine update. A run that stages a name and then fails before `flyctl deploy`
  leaves the change pending — and Fly documents what the stage means, which is *not*
  "it takes a deploy": *the staged secret will be available only on Machines that are
  started or updated after the `fly secrets set` command was run*
  ([fly secrets](https://fly.io/docs/apps/secrets/)), because secrets are read from the
  vault at boot. This app pins `auto_start_machines = true` (§6.2) as its self-heal
  path, so a Machine that stops — host failure, crash-loop give-up, an operator stop —
  starts again on the next request and boots **with** the staged secret. That re-arms
  the mitigation with **no deploy and no run**, before any gate sees it — this is the
  one path the ledger header records as NOT closed. **What the gate settles** (the
  header's open question): `fly secrets list --json` — the source this gate reads —
  lists a staged secret by name, and the [`fly secrets list`
  reference](https://docs.fly.io/flyctl/cmd/fly_secrets_list) documents the deployment
  status reported beside it (`Staged` = "staged but not deployed to any machines"; the
  app-level [fly secrets](https://fly.io/docs/apps/secrets/) page shows only
  `NAME | DIGEST | DATE`, so it is not the source for the status), so the NEXT run's
  presence check SEES it and an entry for that name
  fails the run with `MITIGATION NOT IN EFFECT`, ahead of that run's `flyctl deploy`
  and ahead of the `Set all app secrets on Fly.io` staging step. ⛔ That red is on the
  next run, and it is **exit 1**, the `skip-fly-secret-provenance` class: an operator
  arming that bypass for an unrelated stale declaration applies the pending value
  silently, and the entry also freezes rotation while it stands. Clear the stage
  before re-running (`flyctl secrets unset <NAME> --stage -a tortoise-y4mjjq`, then
  `flyctl secrets deploy -a tortoise-y4mjjq`, and confirm `flyctl secrets list` shows
  no staged entry for the name) instead of bypassing. ⛔ Clearing it is a secret-set
  change and restarts the sole Machine — an ~85 s zero-healthy-instance window (§6.2)
  — so do it deliberately, in a window. Nothing in this repo reads or clears pending
  staged state.
- **`reason` is a review note, never the value.** The ledger is tracked and public,
  and the gate prints every entry's `reason` on a CLEAN deploy (an exit-1 or exit-2
  run reports the violations instead, and quotes the entry's `reason` only in
  `MITIGATION LAPSED`).
- **A lapsed entry KEEPS suppressing on purpose.** Silently re-arming on a date
  is the same unannounced overwrite with extra steps; the deploy goes RED and the
  remedy is one line either way — re-affirm with a new `expires`, or delete the
  entry so the deploy resumes managing the name from GitHub.
- **The belt, for the entry nobody wrote.** Independently of the ledger, the gate
  emits ONE aggregated `::warning::` naming every `gh-secret:` this deploy is
  about to **CREATE** because it is currently absent from the app, and points at
  the ledger. `absent-from-Fly` + `absent-from-the-ledger` reads as *never
  configured* — which is also exactly what a firefighting operator's `secrets
  unset` looks like, so the warning is the only thing covering the normal case:
  the removal happens at 01:20 and the paperwork does not.
- **Tests:** `tests/test_fly_secret_drift.py::TestTheMitigationLedger` (both
  halves, every refusal) and `tests/test_deploy_workflow.py`
  (`test_the_sync_step_honours_the_mitigation_ledger` pins the filter and that it
  uses **bash builtins only** — the gate classifies the payload by executing it
  on a stub `PATH` holding only `fly`/`flyctl`, where a `grep` aborts the run;
  `test_the_ledger_mandatory_set_matches_the_verify_gate` pins the mandatory set
  against the workflow's own `exit 1` branches, so the hardcoded copy cannot
  rot).

### 8.2 The `SKIP_*` bypass convention

Every bypassable gate has **two lanes**: a `workflow_dispatch` input and a repo
variable with a `SKIP_` prefix. On a **push-triggered** run the `inputs` context
is null, so the **repo variable is the only lane** — which is why the incident
procedure sets the variable.

| Repo variable | Dispatch input | Gate |
|---|---|---|
| `SKIP_DB_HEALTH_GATE` | `skip-db-health-gate` | post-release DB health verification (#1719) |
| `SKIP_PACK_SMOKE` | `skip-pack-smoke` | pack-catalog smoke (#1929) |
| `SKIP_FLY_MACHINES_GUARD` | `skip-fly-machines-guard` | Fly machine orphan/crash-loop guard (#1896) |
| `SKIP_FLY_SECRET_PROVENANCE` | `skip-fly-secret-provenance` | Fly secret provenance (§8.1, #4126) |

Rules that hold for every one of them:

- **A bypass is never silent — and since #4759 it is visible in the run
  SUMMARY, not only in a step log.** Every bypass renders through ONE reporter
  (`.github/scripts/deploy-bypass.sh report`): it keeps the `::warning::` and
  appends a uniform block to `$GITHUB_STEP_SUMMARY` naming the gate, the lane
  that fired, and `BYPASSED`. Each deploy job also ENDS with a `Deploy gate
  audit` step (`if: always()`), so a green run states every gate in that job as
  bypassed or not — the absence of a bypass block is never the reader's only
  evidence. Before #4759 the four warnings were also inconsistent (two dedicated
  steps, two inline `echo … >&2`) and the only trace was inside a step log: a
  bypassed gate and a passed gate looked the same in the summary.
- **Set the variable for the incident window and CLEAR IT AFTER.** A bypass left
  set means that gate guards no deploy — check it first when a gate seems never
  to fire.
- **A persistent bypass is DATED, and a machine checks the date.** Setting a
  `SKIP_*` variable also sets a companion `SKIP_<VAR>_SET_AT` = `YYYY-MM-DD`
  (UTC) — the window start. `.github/workflows/skip-bypass-expiry.yml` runs
  daily, ages every set lane against it, and goes **RED** past the window
  (`WINDOW_DAYS_DEFAULT = 7` in `deploy-bypass.sh` — a week never nags during a
  real incident, while a bypass that outlives one working week is stale by any
  reading). A set lane with **no usable start date is a violation too**, so
  forgetting the date fails LOUD rather than falling back to the prose-only
  window #4605 died of. The same age is called out `OVERDUE` / `NOT RECORDED` in
  the summary of every deploy.

  **This is a reminder, never a deploy block.** `skip-bypass-expiry` is a
  separate scheduled workflow with no path to `deploy-hosted.yml`; blocking
  would strand the very incident-fix deploy the bypass exists for. Filing no
  issue is deliberate: the red run is the reminder (GitHub notifies the
  schedule's author) and the noisy alternative — a second bot-issue producer in
  a public repo, with its own dedupe and forgery guards — buys nothing the red
  run and the deploy-time `OVERDUE` callout do not already say.
- **How much a bypass skips depends on the gate's shape.** The two guards whose
  wrapper translates the checker's exit code — provenance (#4126) and machines
  (#1896) — are bypassed for **exit 1 only** (undeclared/stale declarations,
  fleet violations); their **exit 2** (could not determine state) can **never**
  be bypassed and always blocks the deploy. The other two are a plain
  step/job-level `if:` — `SKIP_PACK_SMOKE` skips the whole packaging-smoke job,
  and `SKIP_DB_HEALTH_GATE` skips the whole health step — so nothing in it
  runs, and the bypass is not exit-class-limited.
- **One bypass has a second, NON-incident use.** `SKIP_FLY_SECRET_PROVENANCE`
  also carries the single transition deploy of a `fly-toml-env` route (b)
  (§8.4 step 4, #4568): the declaration is "stale" only until the shadowing Fly
  secret is unset, and the `[env]`-before-`unset` order needs that deploy. Use
  the **per-run dispatch input** there, so nothing is left set and no `_SET_AT`
  window exists. The exit-1 lane releases *every* exit-1 violation in the run, so
  read the violation list and confirm the only entry is the name being moved —
  the run summary names the gate, not the violations.

**A bypass is never the committed default.** Every `skip-*` dispatch input
defaults to the non-bypass value, so clearing the repo variable re-arms the gate
on a dispatch run for every gate in the table — the concrete defaults live in
`.github/workflows/deploy-hosted.yml` (`workflow_dispatch.inputs`) and are not
restated here. That was *not* true between #1719 and the #4605 re-arm:
`skip-db-health-gate.default` was `'true'` during the RC3 restore window (when
`db.ok=false` was the live prod state), so clearing the variable alone left the
health verification skipped and the input also had to be passed as `false`.
That default was an incident-window mitigation with its own exit condition —
re-arm once the data plane is healthy — and #4605 re-armed it on 2026-09-22
after sampling `/health` showed `db.ok=true` on every completed response.
(`#4538` moved the check into its own job; it did not change this default.) If
the data plane is unhealthy again, bypass **per run** via the input or **per
window** via the variable — the committed default stays `false`.

```bash
gh variable list                                             # what is currently bypassed
gh variable set    SKIP_FLY_SECRET_PROVENANCE      --body true          # during the incident
gh variable set    SKIP_FLY_SECRET_PROVENANCE_SET_AT --body 2026-09-22  # the window start (#4759)
gh variable delete SKIP_FLY_SECRET_PROVENANCE                        # after — REQUIRED
gh variable delete SKIP_FLY_SECRET_PROVENANCE_SET_AT                 # after — REQUIRED
```

The `_SET_AT` date is the window start, never a switch: no gate's lane condition
reads it (`SKIP_<VAR>_SET_AT` cannot bypass anything), and `deploy-hosted.yml`
only binds it into the report step's `env:` to be stated in the summary. Per-run
bypasses via the dispatch input need no date — nothing is left set.

**Why the expiry check reads `vars`, not `gh variable list --json updatedAt`.**
The repository-variables endpoint requires the fine-grained "Variables"
permission, which the workflow `GITHUB_TOKEN` does not carry, and the `vars`
context exposes a variable's VALUE but not its `updatedAt` — so the `updatedAt`
route cannot be a machine check on a scheduled run without a separate
credential (an infra blocker, recorded here rather than silently dropped). The
dated companion variable is read through the ordinary `vars` context, needs no
new scope, and works on the push lane where `inputs` is null. The trade — one
more variable to set — is bounded by the fail-closed rule above: forgetting it
is a violation, not silence.

### 8.3 Why a name can be deliberately Fly-only (#661) — do NOT "tidy" it into a GitHub secret

`REGISTRY_STREAM_KEY` is declared `fly-only:#661` in the manifest, and #661 is a
**closed recorded decision**: the key must be *never present in GitHub*
(operator out-of-band) so registry content confidentiality does not inherit the
GitHub trust boundary — with its own E2E, "a GH workflow cannot decrypt a
registry archive with the Fly-only key". Its `OVERRIDES:` marker is on #661.

Moving it into a GitHub Actions secret **reverses that security decision**;
retiring it breaks registry streaming. If you believe the decision is wrong, the
route is to **reopen #661** and argue the evidence there — not to drop the
`fly-only:` line. A new `fly-only:` entry needs an owner decision, not a
convenience spelling; a bare `unmanaged` entry is not the same thing. Rotation
stays out-of-band: `tools/rotate-backup-keys.py --role registry_stream`.

### 8.4 When the gate fails, where to look

1. The failing run's `::error::` names the exact Fly variable and, for a
   `gh-secret:` declaration, the GitHub secret it expected.
2. Read the entry (or the missing entry) in
   `.github/scripts/fly-managed-secrets.txt` — its header contract states what
   each source token requires.
3. Inspect the live state:

   ```bash
   fly secrets list -a tortoise-y4mjjq
   ```

4. Resolve it by **declaring the real source**: add the propagation line to the
   workflow plus the matching probe line (§8.1), or — for a **non-secret config
   value** — record it in `fly.toml [env]`. That second route is a transition, and
   **the `[env]` value must be on the machine before the secret is unset**
   (#4568; #4471's caution for whoever executes it):

   - **read the current value, then land it** — while the secret shadows `[env]`,
     `flyctl ssh console -a tortoise-y4mjjq -C "printenv <NAME>"` shows the value
     production actually runs. Put **that** in the `[env]` entry — never
     `.env.example`'s default, which becomes effective at the unset below — and
     merge the entry with the `fly-toml-env` declaration;
   - **deploy it, from the merged commit** — apply `[env]` with a `deploy-hosted`
     dispatch carrying `skip-fly-secret-provenance: true` **for that run only**
     (the shadowed declaration is exit-1 class, so that input releases it, and the
     bypass is stated in the run summary; use the dispatch input, never the repo
     variable — nothing is left set). **Confirm this name's shadow is the ONLY
     violation in that run**: the input releases every exit-1 violation, and the
     summary names the gate, not the violations (they are in the step log). The
     secret still shadows `[env]`, so the value the app reads does not change. (A
     config-only operator deploy of the current image — how #4523 did it — also
     applies `[env]`, but runs none of the deploy gates and leaves no run summary
     or audit line; the dispatch is the route.)
   - **wait for the deploy job, not the run, then unset** — a `deploy-hosted`
     **run** can end RED with `[env]` already applied: since #4538 the separate,
     fail-closed `post-deploy-verify` job can leave the run red *after*
     `flyctl deploy` succeeded and `[env]` was applied (§8.5), and a newer push
     landing while a `deploy-hosted` run is still **pending** supersedes it —
     `cancel-in-progress: false` (since #10155) stops a RUNNING deploy being
     cancelled, but a shared group holds one pending run and the newest push
     takes it.
     Require the `deploy-api` job's Deploy step to succeed — unsetting against a
     deploy that did **not** apply `[env]` drops the value. Only then run
     `flyctl secrets unset <NAME> --app tortoise-y4mjjq`;
   - **verify BOTH halves** — `flyctl secrets list -a tortoise-y4mjjq` must no
     longer list `<NAME>` (the shadow is gone; that list is the gate's own input),
     **and** `printenv <NAME>` on the machine must still return the value you read
     at the top (the move is behaviour-preserving). Neither alone is enough:
     `secrets list` says nothing about the value, and `printenv` alone cannot say
     *which* source supplied it.

   ⛔ **The `[env]` deploy must be from the MERGED commit.** From a
   **pre-merge** commit it is the out-of-band application #4568 records: the
   next `deploy-hosted` run re-applied `main`'s `fly.toml` (which lacked the
   entries), removed them, and the value was absent until a later deploy put
   `[env]` back — ~5 h for `TORTOISE_MANUAL_LINKING_ENABLED`. Unset-first
   reaches that same state directly: `fly.toml` is the value's **only durable
   home** (the deploy re-materialises the machine's env from it), so with no
   `[env]` on the machine the unset leaves the variable absent until a later
   deploy. The route relies on Fly applying `[env]` at deploy and preserving
   the machine config across a `secrets unset`; nothing asserts the running env
   (that is #4568's other half), so the two checks above are the only checks on
   the outcome. Until the unset, **every push-triggered `deploy-hosted` run
   fails this gate** (the transitional state is red by design), so finish this
   step as soon as the transition deploy's `Deploy` step succeeds — and do
   **not** clear that freeze with `vars.SKIP_FLY_SECRET_PROVENANCE`, which
   leaves the incident-class lane armed.
5. The provenance bypass's sanctioned uses are route (b)'s transition deploy
   (step 4 — per-run input, nothing left set) and an incident-fix deploy that must
   hand-set a secret, where on a push-triggered run the repo variable is the only
   lane — set it for the window, clear it afterwards, and declare the secret
   anyway. The workflow's own `skip-fly-secret-provenance` input description
   names both uses.

**Rotation:** for a `gh-secret:` name, rotating the GitHub secret is the only
step — the next deploy propagates it. The one exception in ordering is
`FALKORDB_CLOUD_URI`, where the database user must be created **and** the GitHub
secret updated before anything is applied to Fly (§2, "Rotating the FalkorDB
Cloud DB credential").

### 8.5 The post-release DB health gate's phases — the weaker predicate informs, the strongest decides (#4771)

The `post-deploy-verify` job runs `.github/scripts/deploy-health-gate.sh` after
the release. It has **three phases**, and their roles differ deliberately:

| phase | predicate | on failure |
|---|---|---|
| 1 | app reachable (5 quick probes) | **exit 1** — a dead app is a deploy failure, not a DB wait |
| 2 | `db.ok` — the FalkorDB data plane **alone** | `::warning::` only — the run **PROCEEDS** |
| 3 | `/health/ready` — `AND(Supabase control plane, FalkorDB data plane)` | **exit 1** |

**Phase 3 is the only phase that decides the run.** Phase 2 stays because it is
the faster, more specific observation — it *names* FalkorDB — but it is the
**weaker** predicate and no longer gets to decide. The two phases poll
**independent** probes with different budgets: `db.ok` is served from the
background liveness refresher (`_HEALTH_PROBE`), while readiness runs its own
coordinator, `_READY_PROBE`, at request time (`tortoise/hosted_api.py::health_ready`).
So they can legitimately disagree — observed in production on 2026-09-22:
`/health` reported `db.ok=false` on a 1.5 s probe timeout while `/health/ready`
answered `200` on **both** planes.

**This is not a weakening.** Readiness ANDs the *same* FalkorDB data plane (its
probe calls the same `_probe_db()`), so a genuinely unreachable FalkorDB fails
phase 3 too and the run still exits 1. What changed is only that the weaker
observation can no longer decide on its own. **Do not "restore" phase 2's
`exit 1`** — that is the #4771 defect (the #4545 invariant violated at the
decision level, after #4545 had fixed it at the assertion level). The harness
`.github/scripts/deploy-health-gate.test.sh` pins both halves: `db.ok` never true
\+ readiness 200 → pass, and `db.ok` never true + readiness never 200 → fail.

**OVERRIDES:** the general expectation that a deploy gate should fail on **any**
unhealthy subsystem — here the weaker `db.ok` observation *informs* and the
strongest observed predicate (`/health/ready`, an AND of both planes) *decides*,
because two independent probes on different budgets can disagree and only the
stronger one is evidence that the release is actually unready.

### 8.6 When a `deploy-hosted` job fails, an issue files itself — and pages Telegram (#2240)

**What fires.** One step at the end of each of `deploy-hosted.yml`'s three jobs —
`Alert on failure (out-of-band) — {packaging-smoke,deploy-api,post-deploy-verify} (#2240)`,
each guarded by `if: failure()`. It runs `.github/scripts/deploy-api-alert.sh`, which

1. reads the step list the workflow passes (`id=${{ steps.<id>.outcome }}`) and
   takes the **first** step whose outcome is `failure` — the causal one;
2. **files or updates ONE GitHub issue** titled
   `deploy-hosted: deploy-api failed at '<step-id>'` (job-level
   `deploy-hosted: deploy-api failed` when no step was reported), through the
   shared substrate `.github/scripts/auto-file-issue.sh` — so a second failure
   of the **same step** comments `Recurrence #N` on the same issue instead of
   filing a duplicate, and a failure at a **different step** files its own;
3. pages Telegram best-effort through `.github/scripts/telegram-send.sh`.

**Why it exists.** `deploy-api` had no failure observability at all: no
`if: failure()` step anywhere in the workflow, `post-deploy-verify` skipped
exactly when the deploy fails, the availability watchdog reads a stale build as
UP (a stale build still answers `401`), and `deploy-api` is not a required
branch-protection context. A blocked deploy lane was therefore silent — 4.6 days
in 2026-08-30→09-04 (22 consecutive failed runs, zero alerts) and ~2 more days
in 2026-09-29→10-01. This is the missing channel.

**Why all three sites, and not just `deploy-api`.** The three are **mutually
exclusive at runtime** (`deploy-api` is gated on `packaging-smoke`'s result and
`post-deploy-verify` on `deploy-api`'s, so a skipped job cannot also fail), so at
most one alert fires per run. They are all needed: a failed **pack smoke** leaves
the deploy *skipped*, which is as silent as the 4.6-day stall this exists to end.
The issue body says **what a red in that job means**, because the three are not
interchangeable:

| failed job | what it means |
|---|---|
| `deploy-api` | the release was **not** verified end-to-end — nothing shipped if the failure was **before** `Deploy`; **at or after** it a release may be live but unverified (read the `failed step` row) |
| `packaging-smoke` | the deploy was **skipped** — the app did not flip |
| `post-deploy-verify` | the release is **live and unhealthy** (there is no rollback) — the deploy itself succeeded |

**Within `deploy-api`, the notifier covers the JOB, not one gate.** ≥8 steps there
are fail-closed (dependency parity, verify secrets, Fly secret provenance,
migration drift, Fly machines, set secrets, deploy, plus
`check-fly-secret-drift.py`'s exit-2 provisioning path); a per-gate alert would
leave the same silence on the rest. The step id in the title is what keeps a
per-gate reading possible.

**When the failing step is the migration-drift gate**, the issue body additionally
carries the gate's **own** report — the `BLOCKING` versions, the `OUT OF ORDER`
subset, and the ordered remediation. That report is the gate's stdout, teed to a file
in the same step (`$DRIFT_REPORT_FILE`), deliberately **not** a second run of the gate:
a second reading of prod could name a different blocking set than the run being reported.
It is **quoted, not guaranteed verbatim**: the body carries the report's **last 6000
bytes** (a tail — the gate prints the actionable block last), and it declares beside the
excerpt the losses it makes (the 6000-byte cut; a multibyte character split by the cut and
dropped by the squeeze; the non-ASCII bytes dropped by the ASCII fallback when `iconv` is
unavailable, refused to emit, or emitted nothing it could convert — a healthy converter does
that for a tail that is entirely undecodable — or emitted only blank lines, which the shell
strips as trailing newlines). A loss that leaves no excerpt to sit beside is
declared in the state sentence instead, which is where that third converter cause lands. When
neither path produces an excerpt the body says exactly
which state it is in, and **the two read-failure states point at different places**: a report
the alert did not read at all (the variable unset, the file missing, or a named pipe it will
not block on) sends the reader to the
`Check migration drift (fail-closed)` **step log** inside the run — the gate's own stdout is
there, and the alert deliberately does not re-run the gate — while a report that exists but
yields no text (empty, nothing left by the squeeze and its fallback, or one it could not read
through — a directory, or a path that could not be re-read) sends them to the
**run link**. In the two states that carry **no** excerpt, a report **larger than the cap** is named by
its real size, with the statement that only its last 6000 bytes were read, so a blank or undecodable
tail is never mistaken for a blank report (a path that cannot be read at all yields no size to
name, and the sentence says that instead). A carried report **larger than the cap** declares the CUT
and not its size — the excerpt is there to read, so the size adds nothing, and the squeeze loss, when
there is one, is declared beside it as above — and one under the cap states nothing about its extent,
because nothing was cut. When the length comparison that detects a squeeze loss **cannot itself be made**
— the guard compares a count only when it is a non-empty run of at most 18 ASCII digits, so a `wc` that
printed no number, two numbers, a non-digit or a count past that bound is not compared — the body says the
loss is **unmeasured** rather than declaring none: an
unmeasured comparison is not evidence that nothing was dropped. A carried report whose **own size could not be measured** — the size probe is
skipped for a path that is not a regular file, and the size is never guessed when the count does not resolve
to a number — declares the 6000-byte **window** instead of a cut: that only the
report's last 6000 bytes are shown, and that its own size was not used — it could not be measured, or it was
longer than the 18 digits the guard compares. Whether anything was cut is
not asserted in that state: the measurement that could say so was not taken, and the excerpt cannot stand in
for it — the capture strips NUL bytes and the squeeze drops undecodable sequences, so an excerpt shorter than
6000 bytes does not prove the report was under the cap. It never claims an excerpt it is not showing, never guesses the cause when two states are
indistinguishable from there, and the section intro no longer promises a "verbatim" report it
may not be carrying (#12200): on-call reads the body, so a false claim there costs the reader
the trip they were trying to avoid.

**What to do when it fires.** Read the issue, then the linked run. For a drift
block, the remediation is the one the report prints — resolve any `OUT OF ORDER`
version first, then `gh workflow run supabase-deploy.yml --ref main`. **A lane
must never take a production action here:** no DDL, and no
`supabase migration repair --status applied` (the band-aid `#2240` ruled out; a
blanket repair hides real drift, #1001). Close the issue when the streak ends —
that is what ends it; while it stays open the counter keeps climbing.

**OVERRIDES:** the usual "one monitor, one gate" shape — each notifier is
attached to its **job**, not to the drift gate it was filed for, because ≥8 steps
in `deploy-api` are fail-closed and a per-gate alert would leave the same silence
on the rest; and it is one issue per **failing step** rather than one per run,
because a key carrying `${{ github.run_id }}` files a new issue on every failing
run (#2706).

### 8.7 When production runs an old commit — the staleness detector (#10109)

**The gap it closes.** 2026-10-26: production ran **7 commits behind**
`origin/main` for ~9 hours while every readiness signal stayed green —
`deploy-hosted` was red on every run (4 cancelled by its own
`cancel-in-progress: true`, plus a migration-drift gate failing closed), but a
deploy that cannot land **declines nothing**, and every existing instrument is a
decline channel. This is the positive reading that was missing.

- **Workflow:** `.github/workflows/deploy-staleness.yml` (schedule `7,37 * * * *` + `workflow_dispatch`;
  its OWN concurrency group, `cancel-in-progress: false`, and NOT `push: main` — see the workflow header
  for why it cannot be starved by the same group that ate the deploys).
- **Logic:** `.github/scripts/check-deploy-staleness.sh` — reads the deployed commit from the public
  `GET /v1/version` (`commit_sha`, baked by `deploy-hosted.yml` as `TORTOISE_GIT_SHA`), compares it
  to `origin/main` with `git merge-base --is-ancestor`, and states the distance
  `deployed=<sha> main=<sha> behind=<n> behind_deployable=<n> deployable_age_h=<n> deployable_age_s=<n>`.
  Fails (red + ONE deduped issue) when the deployed commit diverged from main, when the revision cannot
  be read — an unreadable revision is a RED, never a pass — when the deploy trigger's `on.push.paths`
  cannot be parsed **unambiguously** (a PARTIAL path set would under-count the deployable lag and read
  green while deployable commits wait, so it is a RED too) — or on **either** of two bounds:
  - **count:** more than `vars.DEPLOY_STALENESS_MAX_BEHIND` **deployable** commits behind (default
    **2**). *Deployable* = touching `on.push.paths` of `deploy-hosted.yml`, read from that workflow at
    run time (never a second copy). A merge confined to `docs/`, `skills/`, `tools/`, `.github/`,
    `website/` or `operations/` (or to `tests/` other than `tests/sample_transcript.txt`, which the
    image copies) advances main **without deploying anything** by the pipeline's own
    declared policy, so it is not staleness — counting it was ~14% false red over the last 300 commits
    of main (20 false-red windows), and an alarm that cries wolf is the defect this check exists to
    prevent.
  - **age:** the OLDEST undeployed deployable commit older than `vars.DEPLOY_STALENESS_MAX_AGE_HOURS`
    (default **6 h**). This is the *"the deploy is missing for ≥ T hours"* arm, and it is the one that
    catches the #10109 shape a count bound alone reports **green forever**: one pending deployable
    commit that never deploys. Stateless — the age comes from the commit's own committer date, not
    from any previous tick's memory. The verdict is decided on **seconds** and `deployable_age_h` is
    floored, so `deployable_age_s` is printed as well: an alert past the bound must never appear to
    sit at it.
  Both bounds are plain integers; a mangled value warns and falls back to its default rather than
  disabling the arm.
- **Harness:** `bash .github/scripts/check-deploy-staleness.test.sh` (the `Deploy staleness detector (#10109)`
  step of `ops-harnesses`).

**The invariant, in one sentence.** The commit production is running must be an
ancestor of `origin/main`, and the distance must be stated. The check states it
even when green, so the bound being approached is visible before it is crossed.

**What to do when it fires.** Read the issue's `reason=` first — it names which bound crossed.

- `reason=behind-deployable` — too many **deployable** commits are waiting. Check
  `gh run list --workflow deploy-hosted.yml --limit 20`: red/cancelled deploys are the cause, and for
  a migration-drift block the remediation is the one §8.6 prints (resolve `OUT OF ORDER` first, then
  `gh workflow run supabase-deploy.yml --ref main`) — **never** a `supabase migration repair`, never a
  DDL, never a production action by a lane. If there is **no run at all** for the pending commits, the
  deploy was never triggered — look at the trigger's path filter, not the deploy's logs.
- `reason=behind-too-long` — the count is within bound but the oldest deployable commit has been
  undeployed past the age bound. Same investigation; the difference is that this is the *"deploys
  stopped landing"* signal, not a burst of merges.
- `behind=` vs `behind_deployable=` — `behind` is every commit on main, `behind_deployable` is the
  ones that can actually change the deployment. A large `behind` with `behind_deployable=0` is **not**
  staleness (the pipeline deliberately does not redeploy for those), and the check reports it green.
- A *diverged* `deployed=` sha (not an ancestor) is a different failure from lag: the app is running a
  revision main does not contain — compare the sha against `git log` before assuming a deploy backlog.

### Deploying the compatibility reader before the SKOS migration (#16210)

The previous hosted reader rejects the new record columns. The application keeps serving during
the backfill, so deploy the compatible reader before starting the migration. The squash of #16198
contains the code but also inherits pending migrations from main. The pre-migration reader build is
`6cd1eb6469ee7b08f9994be8832f83c8a3c40319`, based on `516d6417789f99efc1f675840e7ba4bd3d677ea0`.

1. Refresh main and verify that the reader commit is an ancestor with `git merge-base --is-ancestor`.
   Preserve this history with a merge commit. Check the serving build and the applied migration
   ledger before selecting a release. Stop if the serving build has advanced past the reader or
   the database has already started the upgrade.
2. Run the standard hosted deployment on a branch pointing exactly to the reviewed reader. Keep
   the migration drift check enabled. Verify the workflow SHA, the running build on every serving
   machine and a successful record read with the current schema.
3. Verify the record backup and scratch restore under §3.5. Compare the pending versions against
   the reviewed sequence in #16194 and confirm the replaced timestamp is absent from the ledger.
   Run the standard Supabase deployment on main only after review and CI pass. If it stops,
   inspect committed versions and locks before retrying. Keep the compatible reader serving.
4. Check the applied ledger independently of the image, verify the application switch and
   confirm a new session wrote its journal and Point rows. After SQL starts, any rollback
   target must understand the expanded schema.

## 9. Restore a lost cache graph from the record (#9556 / R8)

If the graph is already refilled but still marked `partial`, use
[§9a](#9a-verify-node-residency-after-a-full-refill). Keep the existing graph.

**When to run this.** The FalkorDB (hot) graph for an org is gone, corrupt, or
wrong, and the **Postgres record is intact** — the record is the truth store and
the graph is the derived cache (§2.0 of `STORAGE-ARCHITECTURE.md`: *"data goes
to postgres and it's loaded to hot (falkor)"*). This verb rebuilds the cache
from the **record**. It is NOT the journal replay (`tortoise rebuild`), and it
never reads a journal: a destroyed cache's journal may be gone too, which is the
whole reason this path exists.

```bash
# 1. Arm and read the record scope FIRST — a restore writes what the record
#    holds for exactly this (org_id, graph_id), so read it before you wipe:
#      export TORTOISE_RECORD_DSN='postgresql://…'          # or --record-dsn
#    ⛔ That DSN is the APP ROLE (`tortoise_record_app`), not `postgres`: this verb
#    READS the record through the read door, which refuses a bypassing role. A
#    `postgres`/`service_role` DSN here exits 2 (UNAVAILABLE — no verdict, and
#    nothing written) with "the record is unreadable (RecordProjectionError)".
#    That message names no role and is the SAME text as a real outage, so read
#    the exception TYPE as the discriminator: `RecordProjectionError` is a
#    refusal (fix the DSN), a driver `OperationalError` is an outage (see
#    "The record's connecting role"). ⛔ A THIRD type is neither of those:
#    `PlacementTableUnavailable` means the cache projection's placement table
#    could not be resolved — absent from the package (an image ships no
#    `docs/`), present but unreadable (including bytes that do not decode), or
#    present but EMPTY (a carrier, or in a source checkout the doc itself, that
#    parses to zero rows) — a fault in the INSTALL, not in the record, and since
#    #10663 the verb names it as such INSTEAD of collapsing it into "the record
#    is unreadable". No DSN or credential change clears it, and the remedy
#    depends on which of FOUR shapes the message names:
#      • CARRIER absent / stale / malformed (wrong `_generated_by`, a bad row, an
#        undeclared table, a `_row_count` mismatch) → regenerate and ship it
#        (`uv run python tools/gen_placement_table.py`);
#      • CARRIER or DOC "EMPTY" / "ZERO rows" → ⛔ check the DOC FIRST, whatever
#        the message quotes. The generator parses the doc, so over a doc with no
#        table it writes an empty carrier, prints `wrote … (0 rows)`, exits 0,
#        and `--check` then agrees — two green reports over a still-broken
#        install. Restore the doc's table first; regenerate only once the doc
#        yields rows again;
#      • DOC unreadable / absent in a checkout → restore the doc, then
#        regenerate;
#      • neither present (an image) → the image lost its package data; ship it.
#
# 2. Restore. --cache-graph is OPTIONAL when the control plane can answer: the
#    name is READ from public.graphs.namespace for this tenant, never derived.
#    With NO readable fact the verb REFUSES (exit 2) — an assumed name is not
#    enough for a verb that WIPES (see below).
python -m tortoise record-restore \
    --db "docker://<user>:<pw>@<falkordb-host>:<port>" \
    --org <org_id> --graph <graph_id> \
    --cache-graph <the graph to restore>

# Bounded run (writes at most N nodes, N >= 1). ⛔ `bounded` is set on EVERY bounded
# run, and `coverage` follows the COUNTS, not the flag: a bound at or above the record's
# node count is `complete` UNLESS the record carried rows the projection refused (a
# blank-keyed `:Session`), which is `partial` at any bound (see the "`bounded` vs
# partial — the flag is not the state" bullet below):
python -m tortoise record-restore … --limit 500
# Machine-readable:
python -m tortoise record-restore … --json
```

`--limit 0` is REFUSED (exit `2`, before any write): it would wipe the cache and
write nothing — the destructive no-op this verb exists to prevent — so it is
refused before the target graph is even opened.

**Restoring into a production graph name.** The L2 wipe guard refuses a server
graph whose name does not start with `test_`/`tortoise_test` (`org_<id>`,
`g_<id>`, `live-v4`) with exit `3`, pre-wipe (opening the target projection may
still create the graph and its `:Meta` marker). To restore into a
production graph deliberately, pass an exact-name confirmation:

```bash
python -m tortoise record-restore … --cache-graph <exact graph> \
    --confirm-production-graph <exact graph>
```

The value must be **exactly** the resolved cache graph name (string equality —
empty, whitespace, wildcard, prefix and mismatched values are refused pre-wipe,
before the target graph is opened). A confirmed wipe emits one `WARNING` from
the graph guard naming the confirmed graph before executing, and the default
without the flag remains fail-closed (exit `3`).

**Exit codes — the next step keys on the code, not on the log:**

| code | meaning | next step |
|---|---|---|
| `0` | restored; `nodes_written`/`relations_written` are **measured off the cache after the rebuild** (not the plan's size) | compare `nodes_written` with `nodes_selected` — the projection's own plan size AFTER its refusals (`refused_keys`: a record row the projection declines to project) and AFTER `--limit`. Those refusals are not a restore shortfall, so `nodes_selected` is the denominator the verb itself enforces, and it is reported beside the measured count. `record_nodes` / `min(record_nodes, --limit)` is only the FALLBACK for a projection that reports no `nodes_selected`; `rebuild_from_record` always reports it, so on this verb the fallback never applies. Equality is REQUIRED (a shortfall beyond that is refused as exit `2`), so a `--limit 500` run over a 5,000-node record exits `0` at 500 and is not a fault. `relations_written` is different: it MAY legitimately be lower, because a relation statement MATCHes its endpoints and a record that does not carry them makes it a no-op (R4). Read `relations_not_written` — a shortfall there is the declared-partial state **`relations-not-hot`**, named in `declared_partial`, and it is never a silent part of a `complete` claim: `coverage` is a statement about NODE keys only |
| `3` | **REFUSED before any write** (empty source, the cache's wipe guard): no row of the record's state was written | read the printed reason — each has a different remedy. ⚠️ The source-side refusals fire BEFORE the target graph is opened, but the L2 refusal is asked of a **projection**, and opening one creates the graph and MERGEs its own `:Meta` bookkeeping marker — so a refused run can leave an empty graph behind. That is the projection, not a restore |
| `2` | **no verdict** (no/invalid DSN, `psycopg2` absent, unreadable record or cache, **a `--limit` below 1**, usage error, **a failure during the rebuild**, **a rebuild that left the cache holding none of the record's rows** — including a record that carried relations but no nodes, whose relations cannot resolve their endpoints) | fix the input; for the two post-wipe cases the cache has been **wiped** — treat it as **LOST** (and in every case as UNKNOWN), never as it was. The residency declaration written by the run describes only what the measured counts proved (`declared_partial` includes `not-hot`), so a read after a failed restore is `not-hot`/`degraded`, never `empty`; a successful re-run rewrites it |

`2`'s caveat is `record-reconcile`'s, inherited verbatim: argparse's own
`error()` also exits `2`, so `2` means only *no verdict was produced* — not "the
record is unreachable".

### The four refusals, and why each exists

1. **An EMPTY record scope is refused** (`--allow-empty` overrides, deliberately
   verbose). A restore from no rows wipes the cache and writes nothing, and the
   shipped path RETURNS NORMALLY (`nodes_written: 0`, `coverage: partial`) — an
   exit-0-shaped success that destroyed the cache. The commonest cause is a
   mistyped `--org`/`--graph`: a scope that was never written reads exactly like
   a mistyped one.
2. **A rebuild that materialised nothing is reported as UNKNOWN (exit `2`),
   never as the exit-`3` class** — the record HAD rows, the wipe ran, and the
   cache holds none of them. Exit `3` says "REFUSED, nothing was written",
   which reads as "your cache is as it was"; after a wipe that is false, so the
   wording and the code both say the cache is LOST. ⛔ This only means anything
   because the counts are **measured**: `rebuild_from_record` reads them back
   off the graph after the write, so a projection that wiped and materialised
   nothing reports `0` (and the printed `N node(s)` on a healthy run is the
   number of nodes actually in the cache, not the size of the record slice).
3. **`--cache-graph` is never GUESSED — it is read, or the run refuses.** The
   cache graph's name is not the
   record's `graph_id` scope column: this tree names it `org_<org_id>` (the org
   SDK's isolated graph) or `org_<org_id>_<graph_id>` (the registry/ACL
   namespace). Without the flag the verb asks the control plane for
   `public.graphs.namespace` (the same read `hosted_api._assert_graph_owned`
   makes); with no readable fact it REFUSES with exit `2` and names the spelling
   it would have used. A wrong guess does **not** fail — FalkorDB opens an EMPTY
   graph —
   so the run would report a restore into a graph nobody reads while the real
   graph stayed destroyed. The resolved coordinate and its source are printed
   **before** anything is opened or deleted ("restore target: 'org_x' —
   control_plane (public.graphs.namespace for <graph_id>)"), and the result
   prints the target's **pre-wipe
   count of
   RESTORABLE nodes** (the labels the record can put back) for the same reason:
   `target held 0 node(s) before the wipe` beside `wrote 412` is either a
   correct restore into a freshly-minted graph or a restore into the wrong one,
   and only the operator can tell which. Read it as "restorable nodes", not as
   "every node": opening a projection MERGEs a `:Meta` bookkeeping marker into
   the target, and `:Meta` also carries real state (`calibration_milestone`), so
   the count is stated over the record's own node population rather than
   defined as "everything except bookkeeping".
4. **The cache's wipe guard (L2, #2944) is reported, not swallowed.** A server
   graph whose name does not start with `test_`/`tortoise_test` is refused as
   destructive, and **unconfirmed** production graph names (`org_*`) fire this
   refusal on a real restore (exit `3`, with the guard's own reason). The verb
   does not paper over it: the supported production door is an explicit
   exact-name operator confirmation, `--confirm-production-graph
   <EXACT_GRAPH_NAME>` (exact string equality with the resolved graph name; the
   accepted wipe logs one audit `WARNING` naming the graph — see "Restoring
   into a production graph name" above), while the unconfirmed default stays
   fail-closed. The **drill** (below) still runs against a `test_`-named graph.
   Do not "make it work" by renaming a production graph into a test-prefixed
   one to get past the guard — the next real wipe would then have a name that
   lies about what it is.

### The two declared-partial operator states

A restore can be correct and still leave the cache **not fully hot**. Both
states have their own reason string, and neither is an absence (§17.3):

- **`not-hot`** — the run left part of the record's NODE set unwritten, or its declaration is `coverage=partial`. Read **`unwritten_keys`** to
  see that count: it is the not-hot set. ⛔ Do NOT read `declared_keys` for this
  — a `complete` declaration covers the whole record and enumerates NOTHING, so
  `declared_keys` is `0` on a perfectly complete restore while
  `unwritten_keys` is `0` too. A read for an unwritten key is a **residency
  miss**: it `degraded` on read and is served from the record, and it is
  **never** reported as `empty`. ⛔ **The remedy depends on WHY the key is
  unwritten, and the two cases are not the same command.** If the run was
  `bounded` and the bound cut the set, re-run without `--limit` — that makes the
  cache fully hot. If instead the record carried a row the CACHE cannot address
  (a blank-keyed `:Session`, reported as `refused_keys` and named on the human
  line), **no re-run can write it**: the row is unaddressable by construction,
  and re-running only wipes and rebuilds the cache into the identical state.
  That is a record/cache addressability gap (§9's exit-0 row above lists it
  among the declared-partial states), not a writable shortfall — read
  `refused_keys` before reaching for `--limit`.
- **`relations-not-hot`** — every node landed but **N of the record's relations
  did not**, because a relation statement MATCHes both endpoints and the record
  does not carry them (R4). Read **`relations_not_written`**; `coverage` says
  `complete` and is telling the truth about NODES, not about edges — ⛔ do not
  read it as "every edge is back". This is the #3895 shape (healthy counters,
  missing edges), so it is printed, carries its own state name in
  `declared_partial`, and an edge read for one of those relations is a
  residency miss — never an absence. Fixing it is a change to what the record
  carries (the `search_keys` refusal), not a re-run.
- **`bounded` vs partial — the flag is not the state.** `--limit` sets
  `bounded: true` on EVERY bounded run, and the flag decides nothing: a bound at or above the record's node count covers every key the plan could write and therefore declares `complete`;
  `coverage` is derived from the COUNTS, so a run whose bound did not cut the plan but
  whose record carried a row the cache cannot address (a blank-keyed `:Session` —
  `refused_keys`, exit 0) declares `partial` at ANY bound, with
  `declared_partial` naming the shortfall. Read the counts, not the flag. (`--limit`
  below `1` is refused outright: it would wipe and write nothing.)
- **`--allow-empty` over an empty record** — the one state where the declaration
  says `partial` and nothing is short: no record keys exist, so the declaration
  claims none hot (`declared_partial` is empty, `unwritten_keys` is 0) and the
  run made exactly the write the operator stated. A read after it is `not-hot`,
  never `empty` — an empty record is not evidence that the cache should be
  empty. It is logged at WARNING because `partial` is the declaration's honest
  answer for "covers no key", not because anything went wrong.
- **`cache-unreachable`** — the cache did not answer **at all**. This is the
  fourth residency branch: a residency miss with its own reason, never an
  insufficiency and never an absence. While you see this, *no* read of the
  cache — including one that returns 0 rows — is evidence that there is nothing
  there. Fix reachability before drawing any conclusion from a read.

### Quota: a restore is not a billable write (#9556 G5)

The restore door must never be refused by the org's own storage allowance.
`#9559` lands a fail-closed byte gate on the write path; because `rebuild_from_record`
WRITES the graph, a gate inherited here would let the **billing** path defeat the
**durability** path mid-rebuild. Nothing in the verb consults an allowance today;
when the gate lands it must **exempt this lane** (or account it explicitly), and
that is a property of the gate, not of the restore.

### The drill — NOT MEASURED yet, and it says so

A restore that has never been run is not a restore (the `#3895` precedent: a
restore that returned **9,687 / 10,000** edges because its logical dump filtered
the node export but not the edge export — an artifact unrestorable *by
construction*, and a count that read as "nearly fine"). The drill is therefore
part of this section, and its status is stated rather than implied:

| drill step | status |
|---|---|
| verb exists, composes the shipped projection, refuses an empty source | **MEASURED** — `tests/test_9556_record_restore_verb.py` (the file's whole collected set — 42 pins / 43 collected cases when this row was written; `--collect-only` is the authority, and this numeral is a measurement, not a promise, live cache graph included) |
| a restore executed against a **real armed record**, with the restored node/edge counts recorded | **NOT MEASURED** — and the blocker is **not** the arming any more: the record has reported `armed: true` since at least 2026-10-26 (see the Secrets Matrix row for `TORTOISE_RECORD_DSN`), and CI's `TEST_RECORD_DB_URI` is **already armed** (`#9551`, closed 2026-10-23; the `test-record-postgres` job provisions it via `.github/actions/postgres-provision`). What is missing is a **captured session that actually wrote a `journal_event` + `point` row** — an empty `record_write_failures` cannot stand in for one (this section's own rule: it is *NOT* evidence a row was written) — and, for the record leg, a backup-capable **direct** DSN. No number is claimed here for a run that has not happened |
| the production graph name (`org_*`) restorable | **REACHABLE WITH CONFIRMATION, NOT YET DRILLED** — `--confirm-production-graph <EXACT_GRAPH_NAME>` admits the exact name with an audit `WARNING` (#16802); the unconfirmed default stays refused by #2944's L2 graph-NAME guard (refusal 4 above) |

When the record is armed, the drill is: capture into the record (scenario A of
`#9567`), flush the `test_`-named drill graph, run this verb, then compare
`nodes_written`/`relations_written` (both **measured off the cache**) **and** a
per-label count against the **RECORD's** counts — not against the flushed
baseline: a record-sourced rebuild legitimately holds fewer nodes than the
baseline (the eight cache-only classes are dropped by design, §0.5 of
`docs/epics/2026-10-10-7879-postgres-record/06-cache-projection.md`) and fewer
relations (the `relations-not-hot` state above), so "equality with the baseline"
would report a correct restore as a failure. The baseline is context for the
log; the record is the reference. Record the counts in the run's artifact; do
not put them in this section, where they would rot.

### What this does not do (so it cannot be cited for it later)

- **It does not migrate the owner's existing graphs** into the record — deferred
  by owner statement (2026-10-22, #9567). A restore copies record → cache; a
  graph that never reached the record is not in the record to restore from.
- **It does not serve reads** — that is #7970. It does not reconcile
  (`record-reconcile`) and it does not write the record (`record_writer`).
  ⚠️ **§9.4's verbatim fetch is its own verb, `record-text` (#9555 / R7)** — see
  §9b below. This one restores the CACHE; that one serves the
  RECORD's text, and neither reads the other's store.
- **It is not a backup of the record.** Restoring the *record* itself is the
  backup/restore posture in #9557; this verb restores the **cache** from an
  already-restored record.

## 9a. Verify node residency after a full refill

Use this offline procedure after repairing an **existing** graph (#16070).
Changing eviction flags or running `rebuild_all` preserves a partial declaration.
Ordinary `record-reconcile` can exclude cold keys, so a clean result alone
cannot prove a full refill. Recovery checks **all graph-tier node keys and
placed values** for the scope, including cold keys. It changes only the
residency marker. It neither checks relations nor repairs data. Never use
the destructive `record-restore` on a production graph without the explicit
exact-name confirmation (`--confirm-production-graph <EXACT_GRAPH_NAME>`, §9)
— unconfirmed production restores are refused pre-wipe, and an unverified
refill should never wipe the cache in the first place.

1. Stop and drain **all** writers to the record and cache, including workers,
   rebuilds and evictors. Prevent graph drops and remapping through verification.
   `--writers-stopped` is your confirmation. The command takes no maintenance lock.
2. Use a trusted environment with the Supabase control plane enabled,
   `SUPABASE_URL` and its service key configured, and read access to the
   active graph rows. The confirmed namespace must have exactly one active
   owner, matching the supplied org and graph before and after the scan.
   Registry mode cannot verify a namespace.
3. Export `TORTOISE_RECORD_DSN` with the app role's connection string (§9).
   Verify that `FALKORDB_URI` points to the correct instance (`docker://…`).
   For the target `ORG_ID` and `GRAPH_ID`, copy `NAME` from the control plane's
   `public.graphs.namespace`. Both flags must match this exact name.

```bash
python -m tortoise record-reconcile --db "$FALKORDB_URI" \
    --org "$ORG_ID" --graph "$GRAPH_ID" --cache-graph "$NAME" \
    --confirm-complete "$NAME" --writers-stopped --json
```

Recovery reads nodes in ID order and checks each label against its total
count. A short page alone does not prove that the scan finished. If a label
times out, keep writers stopped and rerun with a larger `--timeout-ms`.

Add `--journal "$JOURNAL"` to check the tenant's journal for lag. Omitting
it leaves lag unmeasured. Check the exit code and JSON before resuming writes.

| Exit | What to do |
|---|---|
| `0` | Confirm a nonempty match and read `residency_recovery`. `completed` means the command changed the partial marker to complete and verified it by reading it back. `already-complete` and `undeclared` mean no write was needed. In the latter case the graph still has no marker. |
| `3` | Fix the reported divergence or journal lag separately, then repeat the offline check. The marker was not changed. |
| `2` | Recovery was refused or inconclusive. Check the namespace, graph, record scope, access and marker. An empty comparison or a malformed, duplicate or changed marker cannot authorize recovery. |

After an interruption, timeout or failed readback, **the write may have landed**.
Keep writers stopped, resolve the cause and rerun the same command. If the
transition succeeded, expect `already-complete`. Never clear the marker by hand.

## 9b. Serve §9.4's VERBATIM source text from the record (#9555 / R7)

**When to run this.** §9.4 makes the claim→source link load-bearing: *"at answer
time, send the source's VERBATIM text, not the extracted claim"* (measured 15.9 /
22.0 pts). §9.1 places that text in Postgres — the S1 narrative in
`public.session_narrative`, the raw turns in the episodic `public.point` rows —
so this verb serves BOTH from the record alone: **not the journal, not the graph.**
It is therefore the one evidence path that still answers with the graph gone.

```bash
# By session (the narrative + its transcript + the redaction count):
python -m tortoise record-text \
    --org <org_id> --graph <graph_id> --session <session_id>

# §9.4's own shape — "the verbatim text behind this claim" — by source url.
# The link is public.source.session_id, a COLUMN, so it survives the cache:
python -m tortoise record-text --org … --graph … --source-url 'session:<session_id>'

# Rendering bound only (the REPORTED turn count is never capped):
python -m tortoise record-text … --session <id> --limit 20 --json
```

**A `--source-url` miss says WHICH miss it was.** "No such source in this
tenant" and "the link resolved, the session holds no text" send you in opposite
directions, so the verb prints the distinction rather than a generic absence
(`--json` carries it too, as `source_linked` / `linked_session_id`, because
`session_id` is `null` for both):

- `… nothing was resolved, so nothing was proven about a session's text` — no
  `public.source` row for that url in this tenant, or its `session_id` is unset.
  The url is wrong, the capture never landed, or you are in the wrong tenant;
- `… the source's link resolved to session '<id>', and the record holds no text
  for that session` — the link IS good, so look at that session's capture.

**Exit codes — and the 3-versus-2 split is the reason the verb exists:**

| code | meaning | next step |
|---|---|---|
| `0` | served: the narrative and/or the turns came back, with `redactions`, `turn_count` and `turns` **read from the record** | use the text; `--json` carries the same numbers |
| `3` | the tenant was **SCOPED AND READ** and the record holds no §9.1 text for that key — an honest absence (a session captured before the narrative carrier landed, one whose distillation produced no narrative, or a mistyped `--org`/`--graph`, which is a tenant that holds nothing) | check the session id / scope; do NOT read it as "the record lost the data" |
| `2` | **no verdict**: no/invalid DSN, `psycopg2` absent, an unreadable record — **or a connection the tenant prologue REFUSES** (a role that bypasses RLS; a tenant GUC that did not stick) | fix the DSN/role. ⛔ A connection that cannot be scoped is reported HERE, never as `3` |

⛔ **Why an unscopable connection is `2` and not `3`.** A tenancy-filtered read
returns **0 rows silently**: the app role with no tenant GUC, or a transaction-mode
pooler that dropped it, answers "this session has no narrative" about a session
that has one. So the verb installs the record's **own tenant prologue**
(`record_projection.scope_connection`) before any read: it sets
`app.current_org_id` transaction-locally, **reads it back**, and refuses a
connection whose role can bypass RLS — every refusal is `2`. Once it returns, the
connection is provably scoped to one tenant, so a zero-row answer is a true
statement about that tenant and `3` is an answer rather than a guess. That is the
G1 note on #9555 and the app role from #9600, not a hypothetical.

⛔ **The DSN must therefore be the app role** (`tortoise_record_app`), exactly as
`record-restore` requires: a `postgres`/superuser DSN exits `2` with the role
named. ⚠️ If you spell the role as a libpq connect option
(`…?options=-c%20role=tortoise_record_app`) rather than as the DSN's user, that
still works here — the verb no longer passes its own `options=` to `connect()`,
which would have replaced yours (a measured defect in the first draft).

**What it does NOT do.** The hosted ask/answer path's own verbatim fetch is not
wired here: it is an MCP/SDK **surface** change, and `AGENTS.md` → *MCP/SDK Surface
Approval* puts that behind Daniel's sign-off. This verb is the operator path.

**Verification.** `tests/test_9555_narrative_carrier.py` — the carrier in the
write path, the shape-keyed projection, the record-only read, and this verb's exit
codes against a real Postgres, **run as the app role** (armed in CI's
`test-record-postgres` job, which asserts zero skips).
`tests/test_9555_narrative_cache_rebuild.py` — the cache destroyed and rebuilt
from the record alone, with the narrative and the redaction count identical across
the wipe. ⚠️ That leg needs **both** a record Postgres and a FalkorDB, and **no CI
job arms both** (the armed record job provisions no cache; every FalkorDB job sets
no record DSN), so it runs only on a manually-armed lane — stated here because an
operator who read the line above as "CI defends this" would never run it.

## Secrets Matrix

| Secret | tortoise-y4mjjq (Fly.io) | FalkorDB Cloud | GitHub Actions |
|--------|----------------------|---------------|----------------|
| FASTAPI_INTERNAL_KEY | ✅ (set via GitHub secret → Fly) | — | ✅ |
| TORTOISE_SECRET_PEPPER | ✅ (set via GitHub secret → Fly) | — | ✅ |
| FALKORDB_CLOUD_URI | ✅ (set via GitHub secret → Fly) | ✅ (instance creds) | ✅ |
| FLY_API_TOKEN | — | — | ✅ |
| CLOUDFLARE_API_TOKEN | — | — | ✅ |
| TORTOISE_BACKUP_KEY | ✅ (base64 32-byte AES-256-GCM key) | — | ✅ |
| R2_ACCOUNT_ID | ✅ | — | ✅ |
| R2_ACCESS_KEY_ID | ✅ | — | ✅ |
| R2_SECRET_ACCESS_KEY | ✅ | — | ✅ |
| R2_BUCKET | ✅ (`tortoise-backups`) | — | ✅ |
| RESEND_API_KEY | ✅ (billing + transactional email, #310/#307) | — | ✅ |
| RESEND_FROM_EMAIL | ✅ (single managed sender identity — #1136; default `noreply@premiselabs.co`) | — | ✅ |
| BILLING_FROM_EMAIL | optional (distinct billing sender override — #1136) | — | ✅ |
| BILLING_NOTIFY_TO | ✅ (ops inbox for billing email) | — | ✅ |
| TORTOISE_RECORD_DSN | ✅ **AUTHORISED (owner 2026-11-03) — the 2026-11-01 postponement is SUPERSEDED; read [Arming the Postgres record](#arming-the-postgres-record--tortoise_record_dsn-epic-7879-r1-9548) below before acting.** The value **is already on Fly**. `GET /health` (`api.premiselabs.co`) read `"record":{"armed":true,"ok":true,…,"record_write_failures":{},"record_non_journal_skips":{},"record_position_unproven":0,…}` at **2026-11-05T11:38:16Z** (re-measured). ⚠️ **Read that emptiness for exactly what it is:** it **falsifies "writes are failing"** — the `write_failed: 32` this row used to quote is a 2026-11-02 reading — but it **cannot establish that a row was written** (see this section's own rule **"`record_write_failures: {}` is NOT evidence that a row was written"** and its capture-verification step — an empty counter has more than one cause and does not say which). It is **not** evidence the record is healthy, and an empty counter **cannot** say whether the dropping stopped — and the dropped rows recorded on `#9548` (302 at the 2026-11-02 measurement, 331 in the 2026-11-03 owner decision) remain unreaped. ⚠️ **The build attribution this cell used to carry is SUPERSEDED:** it read *"the serving build is `fc6a8a64b` (`migrations_head: 20261030000001_oauth_consent_tickets`), which predates `#10648`/`fafb8fdcc` and does not carry it"* — true until the deploy at **2026-11-05T23:14:03Z**. Re-read **2026-11-05T23:54:47Z**: `build.commit_sha` = **`46ea687dc`** and `migrations_head` = **`20261102000002_record_point_search_keys_text`**, and `git merge-base --is-ancestor fafb8fdcc 46ea687dc` exits **0** — so the deployed code **does** carry `#10648`. ⛔ **Do not read `migrations_head` as the applied schema** (this file's own `migrations_head` row: it is the highest migration the IMAGE CARRIES): whether `20261102000002` is applied to the database is read from `supabase_migrations.schema_migrations` — **not by that `/health` read**, but it **WAS measured, 2026-11-05T23:07:38Z**, by the fail-closed drift gate (see §"Arming the Postgres record" below: both migrations RECORDED APPLIED). Re-read `/health` before reusing any *endpoint* value here; the LEDGER question is the gate's to answer, and `/health` cannot answer it at all. Setting it **arms the Postgres record** (epic #7879 R1) via GitHub secret → Fly — already done, so **the arming is not the remaining work.** ⛔ **The remaining work is ORDERED, and it is not "migration + backup":** the 2026-11-03 decision puts a **verified backup FIRST** (*"No migration runs on an unbacked store"*), and **that first step is the live blocker** — a missing `TORTOISE_RECORD_BACKUP_DSN` (see the credential table in §"Arming the Postgres record"). This row is not a licence to run the apply. ⚠️ Its **user must be `tortoise_record_app`** (R6, #9554), never `postgres`/`service_role` — see [The record's connecting role](#the-records-connecting-role-r6-decision-2026-10-22-9554) below | — (the record is a Supabase Postgres project, not FalkorDB) | ✅ **set** — the GitHub secret and the Fly secret both exist; the app has reported `armed: true` continuously since at least 2026-10-26 (**measured on #9548**, quoted here, not re-measured — the row's former "value NOT created yet / no such GitHub secret exists today" was measured false). The *arming* procedure is [Arming the Postgres record](#arming-the-postgres-record--tortoise_record_dsn-epic-7879-r1-9548) — ✅ authorised 2026-11-03, gated by its own backup-first precondition |
| TORTOISE_RECORD_SERVE | ✅ **A live Fly secret, armed `prefer` out-of-band** (a **mode flag**, not a credential — no secret material to rotate) — declared `fly-only:#13209`, so it is deliberately absent from version control; the `fly secrets unset` in §"Arming the READ path" below must delete that declaration in the same change | — | — (no GitHub secret, so CI stays `off`) |
| TORTOISE_RECORD_VECTOR_LEG | ✅ **A live Fly secret — the record's DENSE (vector) leg's arm/rollback lever** (a **three-state switch**, not a credential — no secret material to rotate; `unset` = **armed for the READ** since `#13610`, an explicit falsy (`0`/`false`/`no`/`off`) = **the ROLLBACK**, and any explicit truthy (`1`/`true`/`yes`/`on` — `env_truthy.TRUTHY`) = the only posture `arm_is_explicit()` accepts, i.e. the arm that **retires the in-graph vector index** at setup). Set and reverted OUT-OF-BAND — declared `fly-only:#7879`, so it is deliberately absent from version control and **no deploy sets it**; the `fly secrets unset` in §"Arming the DENSE (vector) leg" below must delete that declaration in the same change. ⛔ This row asserts **no value**: the deploy never assigns the name, so whatever is live is carried across untouched, and the live value is the operator's decision | — (the dense read is served from the Postgres record **where the per-label coverage count verifies**; until it does the graph answers and keeps its copy — see §"Arming the DENSE (vector) leg" below) | — (no GitHub secret, and one must not exist: a value stated by CI would ship a product decision — an explicit arm retires indexes, a rollback disarms the leg — as a side effect of deploy plumbing, and `flyctl secrets set` being additive means it would silently re-arm an operator's rollback on the next deploy) |
| TORTOISE_RECORD_ALLOCATE | ✅ **The record allocator's CUTOVER switch** (a **mode flag**, not a credential — no secret material to rotate; shipped default **OFF**, and a value it cannot parse reads OFF too) — set out-of-band with `fly secrets set TORTOISE_RECORD_ALLOCATE=1` **only after** every graph is seeded and armed, per §"Arming the allocator's cutover" below. Declared `fly-only:#12894`, so it is deliberately absent from version control; the `fly secrets unset` below must delete that declaration in the same change. ⛔ **Unsetting is NOT the revert** — read the section before touching it | — | — (no GitHub secret, and one must not exist: an assignment from CI would either arm a graph nobody seeded or never run at all) |
| TORTOISE_EMBEDDER_WARMUP | ✅ **The embedder warm-up's ON/OFF EMERGENCY SWITCH** (a **warm-up switch**, not a credential — no secret material to rotate; `0`/`false`/`no`/`off` **DISABLE** the warm-up, anything else including unset leaves it **ON**) — the value is **version-controlled** in `fly.toml [env]` (`TORTOISE_EMBEDDER_WARMUP = "0"`, production's live value) and declared `fly-toml-env` in `.github/scripts/fly-managed-secrets.txt` (#13923 / #13926), so flipping it is a merged `[env]` edit, not an out-of-band secret. ⛔ **While a Fly secret of this name is on the app it SHADOWS `[env]`** — true as of **2026-11-20**, and a VOLATILE fact, so re-measure (`flyctl secrets list -a tortoise-y4mjjq`) rather than trusting this sentence — so the versioned value is dead until that secret is unset **after** a deploy applied `[env]` — the four steps and their failure modes live in the manifest's route-(b) block, and the transition is tracked in #13923. See §"The embedder warm-up switch" below | — | — (no GitHub secret, and it must stay OUT of the deploy payload: the manifest's own VCS declaration is the source) |

### The embedder warm-up switch — `TORTOISE_EMBEDDER_WARMUP` (#13674)

> ⛔ **This is a WARM-UP switch, not a request-path kill switch.** With it `0`, the app still loads
> the model on the **first request that needs an embedding**, cold, under its own bound. Turning it
> off MOVES the cost to that first request; it does not remove it. The check is
> `tortoise/embeddings.py::_embedder_warmup_enabled` (`:43-53`, `env_flag(..., True)` — shipped
> default **ON**), and it gates **five** read sites:
>
> 1. the SDK engine-init warm-up — `tortoise/embeddings.py::start_warm_up`, gated at `:1364`;
> 2. the SDK **write-path** bound — `tortoise/embeddings.py::await_write_ready_reason`,
>    `:1493` (#13224);
> 3. the SDK **read-path** bound — `tortoise/embeddings.py::await_read_ready_reason`,
>    `:1636` (#13528);
> 4. the **HOSTED (production) lifespan pre-warm** — `tortoise/hosted_api.py::_lifespan`,
>    `:5724-5728` (the reader that runs on the deployed box — the `elif` that CALLS the flag and
>    the thread it starts; the import and the comment above it are not the reader). ⚠️ Re-pinned
>    here by hand: before this, entry 4 cited lines 3818 to 3822 — `_logger.info("… deferred …")`,
>    `except`, `_logger.warning(…)` — until `#14948` retired the arm that flagged it, which is why
>    `main` was red. ⛔ The old range is spelled as PROSE here on purpose: in the arm's own
>    `` `:NNNN-NNNN` `` form this sentence would itself be a non-resolving cite — the exact shape it
>    is describing — and the repaired entry above would be one character from red again. The other
>    four entries and the resolver cite above were re-read at the same time and still resolve.
> 5. the boot pre-warm in the shell — `entrypoint.sh::_prewarm_embedder`, `:426-446`, the `_flag`
>    read at `:432`.
>
> ⛔ Count these in the right UNIT: **three warm-up surfaces** (1, 4, 5) **+ two readiness bounds**
> (2, 3) **= five read sites**. "Five warm-up surfaces" is wrong; "three read sites" omits the bound
> pair. The **function names** are the invariant; the line numbers are a convenience and they MOVE
> whenever `embeddings.py` grows.
>
> ⛔ **Nothing checks these line numbers any more — re-pin them from your own read.** `#14948` retired
> the arm that used to (`tests/test_fly_secret_drift.py::test_the_embedder_warmup_runbook_citations_…`):
> it resolved each cite above by NAME↔NUMBER and required the cited span to CALL the reader, and it went
> RED on `main` when a merge moved the code — because its only repair was editing this document, which
> is the re-pin treadmill that ruling ends. So the line numbers above — and the few further down this
> section — are a HAND-MEASURED convenience, kept because an operator wants a starting point, and a
> merge that moves the code will NOT red anything. Trust the function names in each entry, which is
> what the anchors above are for.
>
> The manifest used to carry a sibling copy and its own pin; this change deletes the `fly-only:#13674`
> block that carried it (#13926 had already taken the name to route (b), and that block landed on top
> of it seven minutes later — which is what produced the duplicate), so there is no second copy to keep
> in step: do not reintroduce one without its own arm.
>
> Number 4 is the one an operator is most likely to miss: it is the production pre-warm, not the SDK
> path, so a box that looks quiet to an SDK-based check can still be paying the load.
> Number 2 and 3 are the second most likely to be missed, and they change behaviour: with the flag
> `0` the **in-process** write and read bounds each return `None` immediately (`:1493-1497`,
> `:1636-1637`), so those paths fall back to the **synchronous in-request load** — that fallback is
> part of what flipping the switch chooses. ⛔ A `worker`/`external` backing is decided ABOVE that
> opt-out, because the flag governs a LOCAL background lane the deployment does not have: a bounded
> write declines `backing_cold` while the backing boots rather than loading anything locally (§4.1.1e),
> and the read answers ready so its round trip can wait out the boot.

**When to flip it.** #13674 Scope item 3 records the `0` value verbatim — *"`TORTOISE_EMBEDDER_WARMUP=0`
is the *emergency* switch it is, not the steady state"*. Production has run it at `0` while the
embedder could not load (`entrypoint.sh:427-430`): paying boot cost for a model the app will not load
is pure cost. The cost context is why the lever exists: a ~432 MB model on a 2 cpu / 4096 MB box. ⛔
Quote the **cold load**, not the import: imports alone measured **156.5 s** (`import torch` 24.1 s +
`sentence_transformers` 132.4 s), but a cold load is ≈ 156.5 + 39.3 = **195.8 s**
(`embeddings.py:894`, `entrypoint.sh:422-423`). Quoting 156.5 s understates what setting `=0` stops
by 39.3 s.

```bash
# Flipping it is a MERGED change — the value is version-controlled:
#   fly.toml [env]                           TORTOISE_EMBEDDER_WARMUP = "0"   # or "1" for the shipped default (ON)
#   .github/scripts/fly-managed-secrets.txt  TORTOISE_EMBEDDER_WARMUP        fly-toml-env
# ⛔ NOT `fly secrets set`: that creates a Fly secret, and a Fly secret SHADOWS `[env]`,
#    so the versioned value would be dead — the gate refuses exactly that state (below).
```

⚠️ **While a Fly secret of this name is on the box it SHADOWS `[env]`** — measured **2026-11-20**, and this is a
VOLATILE production fact, not a property of the tree: re-measure `flyctl secrets list -a tortoise-y4mjjq`
before relying on it. Until that secret is unset,
the versioned value is not what the app reads, so the provenance gate is RED on this name by design.
⛔ **The ORDER is not this section's to restate** — the manifest's route-(b) block owns the four steps
and their failure modes: `[env]` must be **on the machine before the unset**, because until a deploy
applies it the box is running the pre-`[env]` `fly.toml`, and a flag unset on that release falls back to
the shipped default (ON) until one does — ~196 s of extra boot on every boot in the window, measured and
recorded on #13926, **not** an outage and **not** the ~5 h absence of #4568 (which is a different flag,
and the *shape* to avoid: a value missing from the MERGED `fly.toml`). Follow that block; the transition
is tracked in #13923.

Two red states an operator will meet while moving this name. **Both are expected states, not a
regression** — the first is the interval the sanctioned transition passes through, the second is what a
revert split across two changes looks like — and neither can be cleared by editing prose:

| state | what the gate prints |
|---|---|
| the `fly-toml-env` declaration stands while the Fly secret is still live | `STALE DECLARATION — 'TORTOISE_EMBEDDER_WARMUP' is declared fly-toml-env but is also a Fly secret, which shadows [env] (declare the real source instead; for a sanctioned fly-toml-env transition the shadow is unset LAST, after [env] is on the machine — docs/infra-runbook.md §8.4)` |
| the declaration is deleted while the Fly secret is still live | `UNDECLARED — 'TORTOISE_EMBEDDER_WARMUP' is on Fly but declared nowhere in fly-managed-secrets.txt` |

The first is resolved only by unsetting the secret **after** a deploy applied `[env]`; the second by
restoring the declaration — and note that an unset ALONE clears the violation while leaving the name
declared NOWHERE, which the shipped-artifacts test reds on (`no longer declared at all`): an unset is
not a substitute for the declaration.
⛔ **The unset itself is not a third red — it is the one step that is GREEN.** Unsetting the secret while
the `fly-toml-env` declaration stands produces **no violation for this name** (`fly.toml [env]` alone
satisfies the declaration), so an unset that lands BEFORE `[env]` is on the machine is **not** caught
here: its cost is behavioural (flag unset ⇒ warm-up ON ⇒ the ~196 s cold load, #13926's recorded
correction) and the order is prescribed by the manifest's route-(b) block, **not enforced by a red**.
Do not read a green run as permission to unset first. What is NOT green, and must never be merged as
if it were, is DELETING the declaration while the secret lives — that is row 2 above, `UNDECLARED`.
The quotes above are HAND-MEASURED from the messages the gate prints. ⛔ **Nothing binds them any
more:** `#14948` retired the arm that did (`test_fly_secret_drift.py::test_the_warmup_revert_guidance_…`)
because its only repair was editing this document. A reworded violation will therefore NOT red
anything — if you change a violation message in `check-fly-secret-drift.py`, re-read these quotes.

⛔ **And the transition must be PERFORMED AND VERIFIED — but it cannot START from `main`, and that is
the requirement the LANDING satisfies.** While the manifest is
unparseable (`main`'s duplicate pair) every `deploy-hosted` run dies at exit **2**, and exit 2 has no
bypass at all (`deploy-hosted.yml` gates RC=1 only) — so no release can carry `[env]` to the box
and #13923's steps 2–4 cannot begin. Its own status comment states it: *"Steps 2-4 are
blocked until the duplicate is removed."* Removing the duplicate is therefore the PRECONDITION of the transition,
not a substitute for it: follow the manifest's route-(b) block for the four steps (the deploy must be the
`deploy-api` JOB's Deploy step, not the run, and step 4 requires BOTH `flyctl secrets list` and
`printenv`), then re-measure. ⛔ What must not happen is
anyone reading the exit-1 state as done — it is the bypassable class, not the green one. ⛔ **A green suite is not that
verification:** the three states measure differently and only one is green — `main`'s duplicate pair
is exit **2** (`manifest unusable`, NOT bypassable), this route-(b) declaration is exit **1**, and
the REJECTED direction — `fly-only:#13674` with the `[env]` row removed, i.e. reverting #13926, which is
an owner decision (#13923) and not a lane's — is exit **0**, but only while the secret is LIVE: withhold
it and `fly-only:` reds with a STALE declaration (its message is the `fly-only:`-specific one — no test
binds that wording, so it is deliberately not quoted here), because that token requires a real
out-of-band secret (#13941's direction check, measured 2026-11-20). ⛔ The false green is the
other way round: THIS route-(b) state reads exit **0** for this name if the secret list is seeded
WITHOUT it, which is exactly what a fixture that models the transition away does.
The route-(b) PAIR — exit 1 with the shadow, exit 0 with it withheld — is pinned by
`tests/test_fly_secret_drift.py::test_shipped_manifest_matches_the_real_workflow_and_recorded_debt`
(it seeds this name as the live shadow, so this state cannot be reported as clean again). The rejected
direction's exit 0 is a HAND measurement above and is NOT pinned — that test reds first on its
`open_route_b` guard (`… is recorded here as an OPEN route-(b) transition but this manifest declares
it 'fly-only:#13674'`), before the gate even runs. The exit-2 half is pinned by
`::test_duplicate_declaration_is_exit_2`, on a fixture manifest — which is why the duplicate must never
be re-created.

⛔ **The `fly-toml-env` declaration is NOT `fly-only:` and must not be rewritten as one.** `fly-only:`
is RESERVED for a deliberate, PERMANENT out-of-band secret whose issue carries a recorded `OVERRIDES:`
ruling; this value is non-secret config whose source is version control, which is the `fly-toml-env`
route. The checker also refuses a `fly-only:` line for an `[env]` key
(`tests/test_fly_secret_drift.py::test_fly_only_on_a_fly_toml_env_key_is_stale`).

### Arming the READ path — `TORTOISE_RECORD_SERVE` (epic #7879, #12941)

> ⛔ **`TORTOISE_RECORD_DSN` IS A HARD PRECONDITION, AND IT IS A DIFFERENT FLAG.**
> `TORTOISE_RECORD_SERVE` selects **which store answers a read**; `TORTOISE_RECORD_DSN` is the
> record's own connection string (see [Arming the Postgres record](#arming-the-postgres-record--tortoise_record_dsn-epic-7879-r1-9548)).
> Arming the read mode with **no resolvable DSN does not degrade to the cache**: `open_record` raises
> a **structural** `RecordServeError` and `serve_point` re-raises structural errors, so the read
> **fails instead of falling back — but the shape of the failure is per door**, and an operator sent
> hunting one of them will miss the other two: the hosted `GET /v1/points/{id}` answers **500**, the
> MCP door returns an **error payload** (`_safe`, which returns an `_SafeError` rather than raising),
> and the **SDK raises** to its own caller. ⛔ **None of the three falls back to the cache.**
> Check the DSN resolves *first* (`GET /health` → `"record":{"armed":true,…}`).

The three modes (`tortoise/record_serve.py` — `serve_mode()`, ONE parser and ONE registry):

| value | what answers | when to use it |
|---|---|---|
| *unset* / `off` (**DEFAULT**) | the cache, exactly as before #12941 | the shipped default. A typo reads OFF too — an unrecognised value is OFF by design |
| **`prefer`** | **the record first**, then the cache with a NAMED, COUNTED fallback | ✅ **RECOMMENDED.** Every armed read reads its own writes, and the dogfood keeps working when the record is slow, down, unasked or has no tenant to ask |
| `record` | the record only — a miss is an absence, an outage RAISES | strict / verification lanes. **No cache branch**: any record failure is a 500 or a refusal on every read. ⚠️ One door qualifies the middle clause: the BARE by-id entity door (`tortoise_get_entity(<id>)`, #13093) serves only the labels whose record parity is measured, and it can never answer an absence while EITHER blocker stands — an unserved label (`Event` — #15940, `Source` — #9710) **or** a `Source` nameable by a bare `id` that the record only addresses by `url` (`record_serve.ENTITY_UNION_ADDRESS_RESIDUALS`, #13351). So TODAY **every** miss on that door — including one for a label it DOES serve — is `not-hot`, never an absence, and the **`record` arm** counts nothing for it |

⚠️ **`prefer` is RECORD-FIRST, not "cache when warm".** `_from_record()` runs before any cache
consult — that is deliberate (`record_serve`'s `MODES` block, #10602's lane design). The
"cache when warm, fall back to the record" phrasing in #12941's summary is **not** what was built;
see the `OVERRIDES:` line recorded on #12941.

**What changes on an armed read — two things, and both are consequences of record-first:**

1. **Latency: a Postgres round trip per read.** The leg is bounded on all three doors by
   `monitoring.record_read_timeout_s()` (**9.0 s**, pinned *below*
   `mcp_auth._TRANSPORT_WAIT_BOUND_S` = 10 s so the lane's legible refusal — not a transport timeout
   — is what a saturated caller sees). A bound miss under `prefer` answers from the cache with
   `fallbackReason: "record-read-bound-miss"`.
2. **The wire shape.** A found read names the store that answered (`servedFrom`, and
   `fallbackReason` when there was a fallback), and an answer **no reachable store could SEE**
   carries `residency: "not-hot"` instead of an empty dict (#7952 — a cache miss must never be
   reported as an absence). ⚠️ **`not-hot` is deliberately TRUTHY**, so a write-verification written
   as `if result:` reports a node this store could not see as a *successful write*: test
   `result.get("id")`, or refuse the `residency` marker. The same rule is stated in the
   `tortoise_get_point` / `tortoise_get_operator` registry descriptions, which is what a client
   codes against.

**Unsetting restores today's behaviour byte-for-byte** — `serve_mode()` reads unset, blank, `0`,
`false`, `no` and `off` as OFF, and the `off` shape is pinned by the `off`-mode tests in
`tests/test_12941_read_your_writes.py`.

```bash
fly secrets set TORTOISE_RECORD_SERVE=prefer -a tortoise-y4mjjq   # applies on the next deploy
fly secrets unset TORTOISE_RECORD_SERVE -a tortoise-y4mjjq        # back to the shipped default
```

**Reading the fallback counter.** `record_serve.fallback_counts()` returns the process's counts by
reason — `record-unavailable`, `record-miss`, `record-tenant-unresolved`,
`record-read-lane-refused`, `record-read-bound-miss`, `record-label-not-served`. ⚠️ It is
**process-local**: it is not published
on `/health` today, so it is readable in-process (and from tests) but **not** from the pod. Do not
read its absence as "no fallbacks happened". (`record-label-not-served` is the by-id entity door's
own reason — #13093: the record answered `no row` for the labels that door serves, and the labels it
does NOT serve could still hold the node. Its repairs are per-label parity (`Event` #15940, `Source` #9710) *and* a
Source-by-`id` probe, so it is kept apart from `record-miss`, whose repair is a backfill.)
⚠️ It is counted in `prefer` mode only: the `record` arm of that door names and counts NOTHING,
because nothing fell back there — read the `residency` marker for that arm, not the counter.

⛔ **On an armed deployment the union door's FALSY absent answer is unreachable for a NAMED id.**
Because coverage is incomplete, every absent name — including one neither store holds — answers
`{"residency": "not-hot", …}`, which is TRUTHY. (The empty key is the one exception: it names nothing,
so in the ARMED modes it answers `{}` without touching either store. `off` is unchanged — it delegates to
the cache accessor exactly as it did before #13093.) An operator or client that tests `if out:` reads
the marker as a found node; read the `residency` field instead. This is stated on
`TortoiseSDK.get_entity`'s own docstring, and it is why the internal readers pass `cache_only=True`.

**Verification.** `tests/test_12941_read_your_writes.py` pins the seam and every door DB-free (a fake
record, a fake cache) — read-your-writes, `not-hot`-is-never-empty, the byte-identical default, and
the bound. `tests/test_record_serve.py` owns the seam's own unit contract.

⛔ **Arming is an OWNER action.** Nothing in the code arms it, and no deploy sets it.

**Provenance — the deploy's gate knows this name is out-of-band BY DESIGN.** It is declared
`fly-only:#13209` in `.github/scripts/fly-managed-secrets.txt` (#13209), and that is why the
fail-closed Fly secret-provenance check no longer reports it as `UNDECLARED`: the ruling above
("no deploy sets it") *is* the property the `fly-only:` token records, so the absence of a
version-control managing source is deliberate, not drift. Two consequences follow, and both are
load-bearing:

- ⛔ **Do not "fix" it by declaring `gh-secret:` or by moving the value into `fly.toml [env]`.**
  Either one makes the deploy the managing source — the ruling above, reversed — and `fly-toml-env`
  also breaks the revert: `fly secrets unset` would then return the `[env]` value instead of the
  shipped `off` default, so turning the mode off would need a code change rather than the one
  operator step above.
- ⚠️ **The declaration is a LIVE state, not a permanent one.** The checker refuses a `fly-only:`
  name that no longer exists on Fly, so the `flyctl secrets unset` above must delete that line in
  the same change — fail-closed on purpose, so a revert is visible in review.

### Arming the DENSE (vector) leg — `TORTOISE_RECORD_VECTOR_LEG` (epic #7879 R1, #11642 / #13610)

> ⛔ **THIS IS NOT `TORTOISE_RECORD_DSN` AND NOT `TORTOISE_RECORD_SERVE`.** The DSN is the record
> being **reachable**; `TORTOISE_RECORD_SERVE` selects **which store answers a read**; this switch is
> whether the record answers the **dense (vector)** read — `tortoise/record_vector.py::ARMING_ENV`,
> read through `cutover_armed()` (the READ) and `arm_is_explicit()` (the in-graph index RETIREMENT).
> Arming it does not make the record the source of anything it has not got: the read is gated per
> label on a coverage COUNT (`record_vector.coverage`), so a deployment that has not backfilled keeps
> answering from the graph **and** keeps writing the graph copy (`mirror_required`).

The three states (`#13610` moved the default; every one of them is a product decision, which is why
**no deploy sets this value**):

| value | the READ | the in-graph index | when to use it |
|---|---|---|---|
| *unset* / blank / unrecognised (**DEFAULT**) | **armed** — the record answers where coverage verifies, the graph elsewhere | **kept, and created at the next setup if missing** — `arm_is_explicit()` is false, so the setup takes `main`'s create path (`projection._ensure_indexes`: *"keep an index found, create one that is missing"*), so a store is never left with neither an in-graph index nor a record leg, and a label with no index keeps `#4997`'s WARNING | the shipped default since `#13610`. A typo is *not* an operator statement, so it reads this row, not the rollback row |
| **`0` / `false` / `no` / `off`** | **ROLLED BACK** — the graph branches answer the dense read exactly as they did before the move | the SAME index disposition as the row above (`arm_is_explicit()` is false on both): kept, and created if missing. ⛔ **The rollback is a READ-path statement, not an index statement** — nothing is dropped, and nothing stored is lost, because the graph write was retained while coverage was unverified | **the documented revert.** Take it when the record must not answer the dense read |
| **`1` / `true` / `yes` / `on`** (explicit truthy, `env_truthy.TRUTHY`) | armed, exactly as the default row | ⛔ **RETIRED at the next setup** — an existing `Point.embedding` HNSW index is DROPPED and never re-created — **only with a record DSN armed**: the predicate is `VECTOR_INDEX_RETIRED ∧ record_dsn() ∧ arm_is_explicit()` (`projection.vector_index_retired()`), so on a DSN-less box `=1` drops **nothing** | only when the record is expected to serve the dense read for the whole corpus. This is the one posture a **typo cannot** produce, and the one that changes a store's shape |

```bash
fly secrets set TORTOISE_RECORD_VECTOR_LEG=1 -a tortoise-y4mjjq     # explicit arm (retires the in-graph index at setup — needs TORTOISE_RECORD_DSN armed)
fly secrets set TORTOISE_RECORD_VECTOR_LEG=0 -a tortoise-y4mjjq     # THE ROLLBACK — the graph answers the dense read again
fly secrets unset TORTOISE_RECORD_VECTOR_LEG -a tortoise-y4mjjq     # back to the shipped default (armed for the read, index KEPT)
```

⚠️ `set`/`unset` restart the Machine. Distinguish the last two: `unset` is **not** the rollback —
the default is armed for the read, so unsetting returns the arm to ON-for-reads with the index kept,
while `=0` is what actually puts the dense read back on the graph. ⚠️ **Neither `unset` nor `=0`
retires anything, and neither one leaves a store index-less**: both take `arm_is_explicit()`'s false
branch, which keeps an index it finds **and creates one it is missing** — that is `main`'s posture and
it is deliberate (`projection._ensure_indexes`'s *"keep an index found, create one that is missing"*).
The index DISPOSITION changes on the explicit-truthy row only — and even there it
needs **both** other conjuncts: `vector_index_retired()` asks `VECTOR_INDEX_RETIRED`
**and** `record_dsn()` **and** `arm_is_explicit()`, so an explicit `=1` with no record
DSN retires nothing (`docs/epics/2026-10-10-7879-postgres-record/08-hosted-prerequisites.md`
states the same: *"Both conditions are asked by `projection.vector_index_retired()`"* —
quoted by symbol, not by line, per that doc's own rule).

⛔ **Arming is an OWNER action.** Nothing in the code sets it, and **no deploy sets it**. Its
provenance is declared `fly-only:#7879` in `.github/scripts/fly-managed-secrets.txt`, which is why
the fail-closed Fly secret-provenance gate no longer reports it as `UNDECLARED`:

- ⛔ **Do not "fix" it by declaring `gh-secret:` / `fly-toml-env`, or by assigning it anywhere in the deploy payload — an
  `ARGS+=(TORTOISE_RECORD_VECTOR_LEG=…)` line in `deploy-hosted.yml`, or an `export TORTOISE_RECORD_VECTOR_LEG=…` in
  `entrypoint.sh`** (the image's `ENTRYPOINT`: Fly injects the secret as env at boot and `entrypoint.sh` ends in
  `exec "$@"`, so an `export` there overrides it for the uvicorn process — with `Dockerfile.hosted`'s entrypoint
  guard silent about it). Each of those makes the
  deploy the managing source, so the deploy would state a value on every run: `=1` retires in-graph
  indexes as a side effect of a deploy, `=0` rolls the leg back — and because `fly secrets set` is
  ADDITIVE, a value the deploy states silently re-arms an operator's rollback on the next deploy.
- ⚠️ **The declaration is a LIVE state, not a permanent one.** The checker refuses a `fly-only:`
  name that no longer exists on Fly, so running the `unset` above must delete that manifest line in
  the same change — fail-closed on purpose, so the revert is visible in review.
- ⚠️ **This section asserts no current value**, and an operator should not read one into it. The
  shipped default is armed-for-the-read; what production runs is whatever is live on the app.
  Measure it (`fly secrets list` shows names, never values): the arm's own evidence is the
  `mechanism: pgvector` marker on a dense read and the `#4997` WARNING's presence or absence at
  setup — not this page.

### Arming the allocator's cutover — `TORTOISE_RECORD_ALLOCATE` (#12894)

> ⛔ **THIS FLAG RENUMBERS LIVE WRITES, AND IT IS ROLLED LAST — AFTER THE GRAPHS, NEVER BEFORE.**
> `record_writer.record_live_allocate()` reads
> `TORTOISE_RECORD_ALLOCATE` **at call time** through `env_flag(..., False)` — read per call, never cached
> at import — and its default is **OFF**, including for any value `env_flag` cannot parse. That fail-safe
> direction is deliberate: the ON arm refuses writes on a graph that has not been seeded.

**What it gates.** With it ON, the live door **allocates** the journal ordinal for a graph instead of
enumerating one. With it OFF, nothing changes on a graph that has not been cut over. Two
consequences, both load-bearing:

1. **On a graph that holds a `public.record_cursor` row, the ENUMERATED arm is REFUSED by name** —
   `record_projection._refuse_an_enumerated_replay` (`tortoise/record_projection.py:8724`; before
   `#14948` this read the number 7569 — a line inside `_narrative_statements`, an unrelated §9.1
   upsert branch. Nothing checks these numbers now, so this one was re-read by hand against the
   definition rather than trusted from the prose). The cursor
   ROW is the fact, not the mode, which is exactly why the flag must be rolled **after** the seeding.
2. **The order is `sweep` → `seed --journal <path>` → `arm` (per graph) → THEN the flag for the box.**
   `tortoise/live_write.py:105-109` states that order and names
   `tools/record_allocator_cli.py`'s `CUTOVER_ACK_TEXT` (`:164-207`) as its authority — that text is the
   procedure, not this paragraph; it also carries the four preconditions `arm` refuses without
   `--acknowledge-cutover` (the flag lives in the WRITER's environment; every graph written after the
   cutover needs its own counter row — the creation hook, `record_writer.provision_graph_record`, is
   best-effort and is not called at `sdk._graph_create`; cutover is per graph;
   and `tools/backfill_copy_turns.py` needs the flag too).

⚠️ **`set` and `unset` both RESTART the Machine.** App secrets are injected at boot, so the restart is
the mechanism by which the change takes effect — schedule it, do not read the brief 502s as a regression.
⛔ **Do NOT reach for `--stage` to dodge that restart.** A staged secret is *stored but not applied*: it
takes effect when the Machines are next started or updated, i.e. at the next `fly deploy`
([Fly docs — Secrets and Fly Apps](https://docs.fly.io/apps/secrets)). That hands the arming moment to
a deploy, which is the one thing this declaration refuses (see **Provenance** below). The restart is the
deliberate act: take it in a window instead.

```bash
fly secrets set TORTOISE_RECORD_ALLOCATE=1 -a tortoise-y4mjjq     # ONLY after every graph is seeded + armed
fly secrets unset TORTOISE_RECORD_ALLOCATE -a tortoise-y4mjjq     # see the warning below before running this
```

⛔ **UNSETTING IS NOT THE REVERT, AND IT MUST NOT BE USED AS ONE.** On a graph that has been cut over,
clearing the flag does **not** return that graph to enumeration — `_refuse_an_enumerated_replay` still
refuses on the cursor row — so an unset turns the record path **OFF** for that graph rather than back to
the old behaviour. The way back is `halt` → `seed --journal <path>` → `reopen` → `arm`, stated in
`CUTOVER_ACK_TEXT` itself.

**Provenance — the deploy's gate knows this name is out-of-band BY DESIGN.** It is declared
`fly-only:#12894` in `.github/scripts/fly-managed-secrets.txt`, which is why the fail-closed Fly
secret-provenance check no longer reports it as `UNDECLARED`. ⛔ **Do not "fix" it by declaring
`gh-secret:` or by moving the value into `fly.toml [env]`.** Either one makes the deploy the managing
source, and a deploy cannot know the moment a cutover is safe: it would arm a graph nobody seeded (the
ON arm's own refusal) or never run at all — the #4126 shape the manifest exists to make impossible.

⚠️ **The declaration is a LIVE state, not a permanent one.** The checker refuses a `fly-only:` name that
no longer exists on Fly, so the `fly secrets unset` above must delete that declaration line in the same
change — fail-closed on purpose, so dropping the lever is visible in review rather than silently stale.

### Arming the Postgres record — `TORTOISE_RECORD_DSN` (epic #7879 R1, #9548)

> ✅ **AUTHORISED AND PARTLY DONE — BUT THE 2026-11-01 POSTPONEMENT BELOW IS NO LONGER LIVE. READ
> THIS BOX BEFORE THE QUOTE UNDER IT.** On **2026-11-03T19:06:10Z** the owner **superseded** the
> postponement for this issue, in a comment on `#9548` headed
> `## DECISION (owner, 2026-11-03) — no customers on the hosted deployment; arming it is authorised`
> ([comment](https://github.com/daniel-ospina/tortoise/issues/9548#issuecomment-6612968196)), verbatim:
>
> > Owner verbatim: *"we dont have customers because i have been postponing for the beta launch until
> > p0 and p1s are fixed. only me is using the service."*
> >
> > **OVERRIDES:** the standing "hosted postponed" ruling — superseded for this issue by the owner's
> > explicit clarification that no customer is on the service and that the beta is blocked on P0/P1 closure.
>
> **What that changes here, precisely.** The *arming* act this section describes is **authorised**, and
> the DSN is **already armed** (`GET /health` → `"record":{"armed":true,…}` at 2026-11-05T11:38:16Z).
>
> ⚠️ **Two LATER owner decisions on `#9548` postdate the 2026-11-03 authorisation, and they are
> relayed here because they lived ONLY on the issue** — which is the defect this section was
> corrected for:
>
> - **2026-11-05T20:58:18Z** ([comment](https://github.com/daniel-ospina/tortoise/issues/9548#issuecomment-6669289145),
>   `owner-decision-relay`) — *"#9548 yes i never authorised to wait. we need this asap."* So
>   **"wait for authorisation" is no longer a valid state**, no lane may cite `#9548` as a reason to
>   pause, and *"the only legitimate stop is a **specific technical blocker**, named with its failing
>   step."*
> - **2026-11-05T22:10:54Z** ([comment](https://github.com/daniel-ospina/tortoise/issues/9548#issuecomment-6670861090),
>   `owner-decision-relay`) — *"doesn't matter much because i'm the only one using tortoise before we
>   finish the p0 and p1 … so just do what's fastest."* So: **arm the hosted deployment directly and
>   apply the pending migrations directly — no staging detour, no rehearsal deploy, no extra cycle to
>   be safe.** *"Fastest" keeps the proofs*: a written row read back, the migrations visible in
>   `supabase_migrations`, a deploy reaching green.
>
> ⛔ **What those two do NOT settle — and a lane must not settle it either:** whether the 2026-11-05
> *"no extra cycle to be safe"* lifts the 2026-11-03 decision's **backup-first** step (1) below. The
> two owner decisions are in tension on exactly that point, and the later one carves out *"anything
> **irreversible to data that cannot be regenerated** — a purge, a drop, an overwriting backfill."*
> The owner resolves it; a lane reports it. Steps (2)–(4) stand either way.
>
> The 2026-11-03 decision keeps a **non-negotiable procedure** in exchange: *(1)* a **verified backup
> first** — dump the Postgres record and confirm it restores, no migration on an unbacked store;
> *(2)* deploy the record migrations, including `20261102000002_record_point_search_keys_text.sql` and
> the tenancy/role migration; *(3)* **measure**, do not assert, `record_write_failures.write_failed == 0`
> on the running deployment plus indicator (a) — a captured session writes `journal_event` + `point`
> rows; *(4)* close `#9548` only once (3) is posted there. ⚠️ **The closure happened WITHOUT it:**
> `#9548` closed **2026-11-06T01:57:25Z** on PR **#11109**'s merge (`74fdd9ca0`), and its **last**
> comment — **2026-11-05T23:15:15Z**, the `arm-9548` status — still reports **indicator (a)** as
> **unreachable**. So **step (3) is still owed**, and the closure is **not** evidence that a
> measurement was taken. Re-read the issue before quoting either state: this sub-section describes a
> sequence whose step (3) has not run.
> ⚠️ **Step (1) is the live blocker, and it is a missing CREDENTIAL, not a ruling:**
> `TORTOISE_RECORD_BACKUP_DSN` and `TORTOISE_RECORD_SCRATCH_DSN` are **absent**, and the DSNs this
> deployment DOES provision fail the backup's checks — on two independent gates, which
> `create_record_backup` applies in this order — `require_direct_dsn` **before** `require_bypassing_role`
> (⚠️ **shapes, not read values**: the table below states what the documented shapes are, never what a
> held value was measured to be):
>
> | held value | gate 1 — `require_direct_dsn` | gate 2 — `require_bypassing_role` |
> |---|---|---|
> | `TORTOISE_RECORD_DSN` | ⛔ **refused by construction** — §"The value" below prescribes the project's **pooler** DSN for the app, and gate 1 refuses a `*pooler*` host | not reached; it also names the RLS-bound app role |
> | `TORTOISE_AUDIT_DSN` | ⛔ **refused if set to its documented shape** — `.env.example` (`TORTOISE_AUDIT_DSN`) prescribes the **Supabase Postgres pooler connection string** for it | not reached; its user is a *bypassing* role (`postgres` per `.env.example`'s shape; `audit_writer` per `#9548`) |
>
> ⚠️ **Read that table for what it is: the GATES are code, the SHAPES are documentation — the held
> VALUES were never read.** An earlier draft of this correction attributed a measurement of them to
> lane `hosted-arm-9548` on `#9548`; that comment (`6613140019`) records the **opposite** — *"No
> local escape: `psql`/`pg_dump`/`pg_restore` are not installed; no `TORTOISE_RECORD_DSN` /
> `SUPABASE_DB_URL` / `DATABASE_URL` in the env"* — and it names `TORTOISE_AUDIT_DSN` nowhere. What
> that comment **does** measure is the pair that is absent: `TORTOISE_RECORD_BACKUP_DSN` and
> `TORTOISE_RECORD_SCRATCH_DSN`, both from its secret listing. ⛔ Its own recommendation — *"a
> Supabase **pooler** DSN … for a role that bypasses RLS"* — is exactly what **gate 1 refuses**, and
> is superseded here.
> ⚠️ **So do not go hunting for a brand-new ROLE** — a bypassing role already exists. What is missing is a
> **DIRECT** connection string (`db.<ref>.supabase.co:5432`, never the pooler) for one, which is exactly
> what `TORTOISE_RECORD_BACKUP_DSN` resolves (`record_backup.py`'s `RECORD_BACKUP_DSN_ENV`). That value has never been held
> in this environment — the blocker is a **credential**, not a ruling.
>
> ⚠️ **NO BACKUP CAN BE TAKEN FROM THIS ENVIRONMENT ON THE DOCUMENTED SHAPES — and the wording that
> made the migrations look outstanding is now false, so it is corrected here rather than left to
> mislead.** ⛔ **"On the documented shapes" is load-bearing, not a hedge:** the credential table above
> states what each held value is *documented* to look like, and `08` §R1 carries the same falsifier —
> *if a held value does not follow its documented shape this inference is FALSE, and then the backup
> is possible today with a credential already held.* Read the value before treating this as settled.
> `GET /health` re-read **2026-11-05T23:54:47Z** serves build **`46ea687dc`**
> (`started_at 2026-11-05T23:14:03Z`). Two facts follow, and they are DIFFERENT facts:
>
> - **The deployed CODE carries `#10648`** (`fafb8fdcc`) — verified in-tree, not from the endpoint:
>   `git merge-base --is-ancestor fafb8fdcc 46ea687dc` → **0**. So "the serving build predates the
>   fix and does not carry it" is **false as of that deploy**, and the drop can no longer be
>   attributed to an unfixed build.
> - **The deployed IMAGE carries both migrations** — `migrations_head:
>   20261102000002_record_point_search_keys_text`, i.e. `20261102000001_graphs_promote_default` and
>   `20261102000002_…_search_keys_text` are in the image too. ⛔ **That is NOT "applied to the
>   database"** — this file's own `migrations_head` row says so in as many words: the value
>   is *"the highest numeric-prefixed `supabase/migrations/*.sql` file this IMAGE CARRIES"*, and
>   *"It is NOT 'which migration has been APPLIED to the database'"*. The applied set is a database
>   fact, read from `supabase_migrations.schema_migrations` — and it was **not** read AT THAT
>   `/health` READING, so it is not claimed there. (⛔ **Not the 2026-11-05 decision's own proof,
>   which is collected:** its proof list is *"a written row read back, the migrations visible in
>   `supabase_migrations`, a deploy run reaching green"*, and the SECOND of the three is precisely
>   the ledger read reported in the next bullet — so that proof IS held. The THIRD, *"a deploy run
>   reaching green"*, is the one this section does not claim.)
> - **Whether they are APPLIED has a measurement too, and calling it "unmeasured" would be the same
>   defect one layer down.** The repo's own fail-closed drift gate, run **2026-11-03T18:56:04Z**
>   (run `41694722380`, quoted in `#9548` comment
>   [`6613140019`](https://github.com/daniel-ospina/tortoise/issues/9548#issuecomment-6613140019)),
>   read `supabase_migrations.schema_migrations` — the artefact that row names — and reported:
>
>   ```text
>   BLOCKING repo-ahead migrations (repo has them; prod's supabase_migrations.schema_migrations has NO row):
>       - 20261102000001
>       - 20261102000002
>     note: BLOCKING list above is the COMPLETE repo-ahead set — 2 of 2 repo-ahead pending
>   ```
>
>   A **complete-set** verdict **at that reading** — so **as of 2026-11-03T18:56:04Z** both were
>   PENDING. (⛔ **Not "independently corroborated then":** the residual-plan row that says *"present in
>   the repo, unapplied in production"* was written **2026-11-05**, so it cannot corroborate a
>   2026-11-03 reading — and its own evidence column is the two migration **filenames**, not a
>   `schema_migrations` read. The gate log above is the measurement; this row only repeats the
>   conclusion.) ⛔ **That is no longer the last measurement either.** The
>   repo's own fail-closed drift gate ran again **2026-11-05T23:07:38Z** — run `42117073101`,
>   `deploy-api` job `127578919481`, the deploy that shipped `46ea687dc` — against prod project
>   `ybetwichurajbfswfeqa`, and printed in full:
>
>   ```text
>   check-migration-drift: repo migrations vs prod (project ybetwichurajbfswfeqa)
>   check-migration-drift: OK (no blocking drift)
>   ```
>
>   With **no** `warn-only repo-ahead migrations` line and **no** `remote-ahead (WARN …` line beside
>   it — the two branches that print one — so `REPO_AHEAD` was **empty**: prod's
>   `supabase_migrations.schema_migrations` **has a row for both**. The gate is fail-closed by
>   contract (its own exit-code table: a missing token, a non-201/200 Management-API answer, or a
>   body that is not a JSON array each exit **2**, never 0), so this is a positive read, not a skip.
>   ⛔ **What it does NOT establish:** the gate reads VERSION ROWS, and says so itself — *"`supabase
>   migration list --linked` — version ROWS only, so it cannot tell you whether the objects exist"*,
>   and *"'repo-ahead' means prod has no schema_migrations ROW — NOT that prod lacks the objects"*
>   (both `.github/scripts/check-migration-drift`). A version row is present because the DDL ran
>   **or** because it was recorded by `supabase migration repair` after a bookkeeping drift (#9613).
>   So: **both are RECORDED APPLIED; the OBJECTS are unread.**
>
>   ⚠️ **WHICH run first recorded them is NOT established — and that is a finding, not a
>   reassurance.** The `supabase-deploy` history around that gate names no clean single apply:
>
>   | run | when | its `deploy` job |
>   |---|---|---|
>   | `41694722380` | 2026-11-03T18:32Z | **`skipped`** — a `push`, not a `workflow_dispatch`; only `check-drift` ran, and that is the 18:56 BLOCKING reading above |
>   | `42091073635` | 2026-11-05T19:45Z | failed in ~17 s (job `2026-11-05T19:45:43Z` → `19:46:00Z`; the `Apply migrations` step itself took 1 s) — its apply never landed |
>   | `42107006180` | 2026-11-05T21:40Z | failed the same way |
>   | `42134064961` | 2026-11-06T00:04Z→00:17Z | ⚠️ **CANCELLED after ~13 min** — the one window nobody has examined, and a half-run `supabase db push` is exactly the shape that can leave a partial apply |
>   | `42136459903` | 2026-11-06T00:55Z | the *job* is marked **failed**, but its *`Apply migrations` step SUCCEEDED* — `supabase db push --linked --include-all` → **«Remote database is up to date.»** The failure is the follow-on `deploy-hosted` dispatch. So this is a **second, later green ledger read**, not evidence of a pending apply |
>
>   ⇒ The ledger claim is **corroborated twice** (23:07:38Z, and `db push` at 00:55:49Z). ⛔ **And no
>   run in that table can be the one that first RECORDED them:** the two runs inside the window died
>   in `Apply migrations` — which **is** the step that runs `supabase db push --linked --include-all`
>   in that workflow (the `--yes` that workflow carries today — `.github/workflows/supabase-deploy.yml`'s
>   `supabase db push --linked --include-all --yes` — was added on 2026-11-06 by #11104, after
>   every run in this table), so there is no earlier `db push` for them to have died "before" — when
>   that push refused `supabase/config.toml` (`[inbucket]` is no longer supported, exit 1) before
>   opening a connection,
>   and the two that could have applied — the cancelled one and the 00:55 one — were both CREATED
>   after 23:07:38Z (the cancelled run 56 minutes after it), so they postdate the reading that first
>   saw the rows. The recorder is therefore an act **this run history does not contain**: an
>   out-of-band `supabase db push`, or a `supabase migration repair` recording a version whose
>   objects were already present (#9613) — which is exactly what the gate's own version-ROWS-only
>   bound permits. ⛔ **Do not read `supabase-deploy`'s red as "the apply never ran"**: that
>   is the same *a red signal means nothing happened* misread this section exists to correct, and on
>   `42136459903` the apply step is **green inside a failed job**. The quoted `#9548` `6669720078`
>   (*"the deployment cannot be refreshed until the migration apply runs"*) was written
>   **2026-11-05T21:14:09Z — before that gate ran** and before the deploy of 2026-11-05T23:14:03Z.
>
> So: the reason this section gave for believing the `point.search_keys` narrowing was absent —
> *"the serving build predates `#10648`"* — **is gone**; and the reason the first cut of *this*
> correction gave for believing it was still pending (*"last read 2026-11-03, both pending, not
> re-measured since"*) **is also gone**, because a later fail-closed read exists and says the ledger
> has both. What survives unchanged is the blocker and the bound: **no backup can be taken from this
> environment on the documented shapes** until a **direct** backup-capable DSN exists (below) — and,
> as the credential table's own falsifier says, a held value that does not follow its documented shape
> would make that false today; and *whether the objects exist*
> is read from **schema**, not from the ledger — `supabase_migrations.schema_migrations` answers
> "recorded", never "applied".
>
> **So the accurate state is AUTHORISED · CODE DEPLOYED (2026-11-05T23:54:47Z) · BOTH MIGRATIONS
> RECORDED APPLIED IN PROD'S LEDGER (fail-closed gate, 2026-11-05T23:07:38Z) · DDL PRESENCE UNREAD ·
> BACKUP CREDENTIAL STILL MISSING.**
> A lane reading this section must not re-derive "postponed"; it reports the missing backup
> credential, and it re-reads the ledger (and, if the objects matter, the schema) before asserting
> either. Both readings are **measurements**, not standing facts — the 2026-11-03 one says what was
> true then, and this one will be stale the moment another deploy lands.
>
> ---
>
> ⛔ **SUPERSEDED — kept as the record of the ruling that was overridden, not as an instruction.** What
> follows is the 2026-11-01 postponement **as it stood**: The owner postponed the
> hosted deployment setup on **2026-11-01T05:58:03Z**, in a comment on `#9548` headed
> `## Owner decision — the hosted setup is POSTPONED` (the issue carries the `owner-decision` label;
> the [comment](https://github.com/daniel-ospina/tortoise/issues/9548#issuecomment-6554166515) itself is
> that ruling's home), verbatim:
>
> > **The hosted deployment setup is postponed until the storage-architecture work and the
> > extractor-architecture work are complete — otherwise we risk filling the hosted store with noise.**
> >
> > **Do not arm, provision, or point anything at the hosted store.** That explicitly covers `#9548`
> > ("arm the record in the hosted deployment — `TORTOISE_RECORD_DSN`") — it is **not** work to pick
> > up; it is gated behind this ruling.
>
> **`OVERRIDES:`** epic #7879 **R1** — this section's own objective, "arm the record in the hosted
> deployment" — and the provisioning steps further down (`gh secret set TORTOISE_RECORD_DSN`, the
> deploy, `fly secrets list`). ⛔ **SUPERSEDED ON 2026-11-03 — the owner authorised this act; see the
> AUTHORISED box at the head of this section.** What stands from the paragraphs below is the DSN's
> **shape** and its **role rule**, plus the fact that the store is already armed. What does **not**
> stand is "this section is reference, not a task list": the procedure is live again, gated by its own
> backup-first precondition (and that gate is currently a missing `TORTOISE_RECORD_BACKUP_DSN`).
> ⚠️ **The store is already armed** (`armed: true`) — and, re-measured
> 2026-11-05T11:38:16Z, `record_write_failures` is EMPTY (the `write_failed: 32` quoted in this note was
> a 2026-11-02 reading). That emptiness **falsifies "writes are failing"; it does not establish that a
> write happened** — see this section's own rule — *"`record_write_failures: {}` is NOT evidence
> that a row was written"* — and its capture-verification step: presence is shown by a
> `journal_event` / `point` row appearing, never by a zero counter.
> It also does **not** prove the drop stopped happening: the dropped rows recorded on `#9548` (302
> measured 2026-11-02, 331 in the 2026-11-03 decision) are still unreaped. ⚠️ **The reason this
> paragraph used to give is now FALSE and is recorded as such:** it read *"the serving build
> `fc6a8a64b` predates `#10648` (`fafb8fdcc`)"* — true until the deploy at **2026-11-05T23:14:03Z**,
> which now serves **`46ea687dc`**, and `git merge-base --is-ancestor fafb8fdcc 46ea687dc` exits
> **0**, so the deployed code carries the fix (re-read 2026-11-05T23:54:47Z; `migrations_head:
> 20261102000002` — the IMAGE-carried head, not the applied set, per this file's own
> `migrations_head` row). So the drop can no longer be attributed to a build that lacks the fix;
> whether it stopped is still **unproven**, because a zero counter cannot prove a write (the bound
> above is unchanged). ⛔ **This paragraph's "never a licence" clause is SUPERSEDED with the ruling it
> serves:** the 2026-11-03 decision authorises the act, so the live state is evidence *and* the
> procedure above is the licence. The authority for **captured sessions** is the **local** record
> under `~/.tortoise/session-events/` — that half is unchanged by either ruling, because it is a
> read-authority statement, not a postponement, and no arming decision touches it. (This sentence
> used to read *"Until the ruling lifts, the authority for captured sessions …"*; the 2026-11-01
> ruling was **superseded**, not lifted — so a condition on *lifting* could never fire — hence the
> unconditional form. `#9548` also closed (2026-11-06T01:57:25Z), but this rule never depended on
> it: hanging an unconditional rule on a lapsed condition is what left a lane unable to tell
> whether the rule still applied.)
>
> **The reopening route — where it lives, and what would lift it.** ⛔ **SUPERSEDED — but NOT by this
> route.** The paragraph below describes the route the 2026-11-01 ruling itself prescribed, and that
> route **was not taken**: it required *"a lane that believes both are complete states that on the
> respective epic **with evidence**"*, and the storage half (`#10000`) is **still OPEN** and the
> extractor work is open too. ⚠️ **Do not quote this section as evidence that the storage
> architecture work is complete — it is not, and the owner did not lift the ruling on that ground.**
> What actually happened is at the head of this section: a **separate** owner decision (2026-11-03,
> no customers on the hosted deployment) superseded the postponement **for `#9548`'s arming (R1)
> only**, and its own marker says so — *"superseded **for this issue**"*. The 2026-11-01 ruling's
> **other** operational consequences are untouched and still stand: an expected `HTTP 402
> quota_exceeded` is not a defect, the **local** record is the read-authority for captured sessions,
> and a client retrying a postponed endpoint is still a defect. The 2026-11-01
> ruling lived on `#9548`, in that `Owner decision` comment, and nowhere else. Its own words for the bar: *"The ruling lifts when the
> **storage architecture** work and the **extractor architecture** work are complete — not on a date,
> and not because a quota became available"*, and **the lifting is the owner's call, not a lane's**. So a lane
> that believes both are complete states that on the respective epic **with evidence**, and asks the
> owner there; it does not re-decide it here, and it does not soften it into "optional".

**What the variable is.** The Postgres record's own connection string, read by
`tortoise/record_writer.py` (`RECORD_DSN_ENV`). The seam is **presence-based**:
unset or blank ⇒ `NOT_ARMED` ⇒ *zero statements, no connection attempt, no
exception* — the record path is inert and capture is byte-identical to a
deployment that never had it. That is why an unstaged name is invisible instead
of broken: nothing goes red, the record simply never receives a row
(`docs/epics/2026-10-10-7879-postgres-record/08-hosted-prerequisites.md` §A8).

**The value.** The project's **pooler** DSN — the same HOST/port/query shape `.env.example`
documents for `TORTOISE_AUDIT_DSN`. ⚠️ Copy that block's *host* shape, not its USER:
`TORTOISE_AUDIT_DSN`'s block shows `postgres.<project-ref>`, and that user is the table owner —
the one role this record must never connect as (see the ⛔ below). And `.env.example`'s own
`TORTOISE_RECORD_DSN` line is a **commented, non-pooler `localhost` placeholder**: it is not the
shape either.
`postgresql://tortoise_record_app.<project-ref>:<urlencoded-password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require&connect_timeout=5`.
⛔ **The user is R6's application role, `tortoise_record_app` — never `postgres` and never
`service_role`.** Both bypass row-level security, which is the record's tenancy boundary, so that DSN
would make §4's *"rows scoped by tenant via row-level security"* false for the only path that writes
customer data. The role, its grants and its login credential are
[The record's connecting role](#the-records-connecting-role-r6-decision-2026-10-22-9554) below.
⚠️ **URL-encode the password** (`@`, `:`, `#`, `/` and `?` are DSN delimiters): a
raw `p@ss:word` does not fail — it parses into a *different* host/user, and
`record_dsn()` cannot catch it beyond the scheme and host checks, so the failure surfaces as
`circuit_open` / `write_failed` writes rather than as a configuration error.
§4 of `docs/architecture/STORAGE-ARCHITECTURE.md` decides **one project with
tenant-scoped rows**, so this is the existing Supabase project — *not* a second
database per team (refused on cost grounds).

**Provisioning — one operator act, then the deploy does the rest.**

✅ **AUTHORISED — the 2026-11-01 postponement this note used to carry was SUPERSEDED on 2026-11-03**
(see the AUTHORISED box at the top of this section). Every command in the block below performs, or
confirms, an act the owner authorised. ⚠️ **They are still not a licence to improvise:** the 2026-11-03
procedure is non-negotiable and **backup-first**, but that ordering is a precondition on the
**migration apply** (R2's `supabase-deploy.yml` dispatch), **not on this block** — this block only
sets the credential and confirms it reached the machine (`gh secret set` → deploy → `fly secrets
list`), so it neither takes a backup nor migrates anything. The backup (dump + restore test) must
run before that R2 dispatch, and **it is blocked today on a missing `TORTOISE_RECORD_BACKUP_DSN`**,
not on any ruling. `armed: true` with `record_write_failures` EMPTY
(re-measured 2026-11-05T11:38:16Z) is the current state to record on `#9548`. The former sentence here
— *"`armed: true` with `write_failed: 32` is a state to report on #9548, not a step to complete"* —
is stale on both counts: the count is 0 and the act is authorised.

```bash
# 1. the value's ONLY home (never a file, never a shell history):
gh secret set TORTOISE_RECORD_DSN --repo daniel-ospina/tortoise   # paste the pooler DSN
# 2. any deploy stages it (push to main, or: gh workflow run deploy-hosted.yml)
#    ⚠️ CHECK THAT `set-secrets` RAN. `deploy-hosted.yml` orders "Check migration
#    drift (fail-closed)" BEFORE "Set all app secrets on Fly.io", with no bypass,
#    so a RED drift gate SKIPS the only step that runs `flyctl secrets set --stage`
#    — the deploy fails, the secret stays in GitHub unread, and the record stays
#    NOT_ARMED. Confirm from the run's own step list, not from the secret existing:
#      gh run view <id> --json jobs \
#        --jq '.jobs[]|select(.name=="deploy-api")|.steps[]|"\(.name): \(.conclusion)"'
#    `drift=failure` + `set-secrets=skipped` ⇒ the value never reached the app.
# 3. confirm the machine carries it — NAME only, never the value:
fly secrets list -a tortoise-y4mjjq | grep -E '^TORTOISE_RECORD_DSN'
```

**Verify it is ARMED, not merely set** — a set variable that reaches an
unreachable or misconfigured database is the one failure this cannot show you.
The first read below answers it directly: `GET /health`'s `record` block reports
`armed`, the value's fingerprint, and the record counters.

⛔ **There is NO `/metrics` route on the hosted app — do not go looking for one.**
The listener on **9090** is the dedicated liveness listener
(`monitoring.start_health_listener` → `_HealthzHandler`), which answers `/healthz`
and returns **404 for every other path** (§6.9 item 2); `serve_health` — the only
server with a `/metrics` route — is started by the standalone
`tortoise health-server` CLI, which is not a `fly.toml` process, and it could not
co-bind 9090 anyway. So
`fly ssh console -a tortoise-y4mjjq -C "curl -s localhost:9090/metrics | grep record_write_failures"`
prints **nothing in every state** — armed-and-writing, armed-and-refusing, and
unarmed alike (`curl -s` prints the 404 body, `grep` matches none of it). An
empty grep is **not** a passing reading: it is the silent `NOT_ARMED` class this
section exists to close, one layer up. Hosted `GET /health` (8000) carries the
record's **arming state and its record counters** in an additive `record` block
(`hosted_api._record_health`, #9548) — but it still does not serve `/metrics`
text, so do not grep the 9090 listener for a counter name.

**Three reads that DO exist on this deployment.**

0. **The arming report — `GET /health`, unauthenticated, no shell needed.**
   The `record` block answers *"is the record ARMED here?"* from the seam's own
   `record_dsn()`, so it cannot report armed for a value the write path would
   refuse, and it collects **no I/O** (an env read, a scheme + host check, in-memory
   counters — never a connection, so an unreachable record cannot fail the probe):

   ```bash
   curl -s https://tortoise-y4mjjq.fly.dev/health | python3 -m json.tool | sed -n '/"record"/,/}/p'
   ```

   | field | what it tells you |
   |---|---|
   | `armed` | `true` = the seam ACCEPTED the value: a Postgres scheme **and** a host (`record_dsn()`'s scheme + host rules). `false` + `error: null` = the supported default-off state (not a fault). `false` + `error` = a value was SET and the seam REFUSED it — a typo'd scheme, a **hostless** value (`postgresql://user:pw@`, the shape a clipped paste produces), or one carrying raw whitespace — and that case is one of five that flip `/health`'s `status` to `degraded` (with `degraded`, `counters_error`, `tenancy_error` and `refusal_error`), because every capture then counts `malformed_dsn` while the record stays empty |
   | `dsn` | the **8-hex fingerprint** of the value, never the value. To answer "is that the value I set?": `printf %s "$TORTOISE_RECORD_DSN" \| shasum -a 256 \| cut -c1-8` — equal ⇒ the machine carries THIS value; different ⇒ a stale secret, with nothing disclosed either way. ⚠️ The code fingerprints the value **after `.strip()`** (`record_dsn()`), so hash the secret the way it is staged: a file ending in a newline makes your `printf` result differ from the process's for the SAME secret. Trailing whitespace is stripped by both — interior whitespace is refused outright, so it cannot reach here |
   | `single_tenant_declared` | must be **`false`** on hosted. `true` means someone armed the process-global org/graph pair, which the multi-tenant app must refuse (#9192) |
   | `record_write_failures` / `record_non_journal_skips` / `record_position_unproven` | the same three keys `monitoring.metrics()` publishes, under the same names — the failure/decline counters this section's "pass bar" reads (read them beside the positive pair in the next row, not as the whole shape), now readable from the pod without `/mcp` auth. ⚠️ All three are **failure/decline** channels: a `{}` here does NOT evidence that a row was written, so read the positive pair below beside them |
   | `record_write_failures_durability` / `record_write_retries` / `record_write_failure_causes` | **whether a refusal can be HEALED, and what the door already tried (#14860)** — and read this BEFORE the counter row above. `record_write_failures_durability` is the SAME counter split by class, `{"lost": {…}, "lagging": {…}, "unstated": {…}}`, each inner map `reason → count`: **`lost`** = no journal line exists for those records (on a graph cut over since #14002 the caller does not append, so the write reached NEITHER store) — **nothing will ever replay them; this is data loss and the number to alert on** — at a RATE over a window (never `any(lost) ⇒ page`: the counters are cumulative and never reset, so a zero-threshold fold pins a deployment red for the life of the process — #10185's forbidden fold). The durable `RECORD_WRITES_LOST` incident instead fires on the lost-write EVENT (the first lost write; `docs/ops/registry-backup-dr.md` § Alert taxonomy + triage), deduped across restarts by the alert store; **`lagging`** = the journal holds them and a replay heals them (in the form README `refusing` names — an enumerated replay is refused on a cut-over graph); **`unstated`** = the counting site could not say — ⛔ **no production site needs it today** (the SDK's three reasons all state their class: `no_journal` and a journal-less `malformed_dsn` are LOST, `seam_unimportable` follows the write), and it stays in the closed set so a future site that cannot answer lands somewhere honest; ⛔ NOT a synonym for `lagging`, which is the reading that hides loss. `record_write_retries` is the bounded retry's own channel, `{"retrying": n, "recovered": n, "exhausted": n}`: the door re-issues a write the server ABORTED (`40001`/`40P01`/`57014`, up to `LIVE_WRITE_MAX_ATTEMPTS`), so **`recovered` is the count the bound SAVED from `lost`**, and `exhausted` means the bound was spent on a persisting cause (contention, a lock holder, a `statement_timeout` the write does not fit) — the record's own warning line names which. A recovered write is **not** counted on `record_write_failures` at all; only a write that survived every attempt is. `record_write_failure_causes` is **WHY** the refused writes failed (#12822): the failing driver class plus its SQLSTATE where the driver sets one, `{"AdminShutdown/57P01": n, "QueryCanceled/57014": n, …}`, or the **bare class** when it sets none — ⚠️ which on the `plan_refused` arm is the PROJECTOR's own class, from an **OPEN** set (a schema not on disk, an undeclared record type, a serialization fault, a migrations-file read fault), and never a driver's, because the plan build before any statement holds no connection. ⛔ That "never a driver's" half is a property of TODAY's plan build, not a structural guard: the door reads the innermost CODED frame of the whole chain, so a plan-build refusal that ever wrapped a driver error would publish that pair here. On `write_failed` (`{"OperationalError": 4}`) a bare class is a fault the driver gave NO SQLSTATE for — most often the connect, but a connection lost mid-statement or inside `commit()` raises the same bare class with the same missing `pgcode`, so this bucket does NOT separate the three the `write_failed` token covers (connect, statement, `commit()`) and must not be read as naming one; ⛔ and a bare class on this arm is not always a DRIVER's: a refusal raised AFTER the plan was built — the tenant-GUC read-back's `RecordProjectionError`, raised with no `from` — is counted on this same token as a bare PROJECTOR class, so the bucket names a FAULT and never who raised it; ⛔ and `AdminShutdown/57P01`, not `OperationalError/57P01`, is what a coded `57P01` produces, because psycopg2 raises the CamelCase PostgreSQL CONDITION class for every coded SQLSTATE (`errors.lookup("57P01")` → `AdminShutdown`, a subclass of `OperationalError`) — an operator greps the condition name — keyed over the life of THIS process — so the counter can be ASKED instead of waiting on a `flyctl logs` grep (six turns of that issue stalled on one `grep 'did not write (write_failed)'`). It answers the divergence the three candidate roots need: `AdminShutdown/57P01` at the tenant GUC is the post-borrow gap (#13168's stated residual), `57014`/`55P03` is contention and wants a bounded statement, and a `RecordStatement`/`DatatypeMismatch` class is a payload shape — three different remedies, which is why one `write_failed` token was not enough. ⚠️ The class is read from the DRIVER's own attribute (`pgcode`, or `sqlstate`), never parsed out of the message text: a record whose PAYLOAD happens to contain `57014` must not be classified as a cancelled statement — and it is taken from the **innermost** frame carrying a code, because the door wraps a driver error in `RecordStatementError` → `RecordWriteError`, so the outer name describes the wrap, not the cause. The map is **BOUNDED** (`RECORD_FAILURE_CAUSE_CAP` entries plus `other`): overflow folds into `other` rather than being dropped, so the cap never LOSES a counted refusal — `sum(causes.values())` equals the refusals that **STATED** a cause. ⚠️ Not every refusal does: an arm holding no exception in scope names no class, and that family is the door's refusals that hold NO exception — the pre-write ones (a position refusal, a refused tenant, `circuit_open`, whose class the refusal that TRIPPED the breaker already counted) AND the POST-write `position_divergence` guard, which refuses AFTER its statements ran, so `{}` beside `write_failed` never means the write did not start — so read it as a rule rather than a list; ⛔ "pre-write" is not the boundary in EITHER direction: the door's `malformed_dsn` arm is pre-write and DOES hold one, yet its silence is deliberate (#16159, settled alongside `journal_collision`): the bare `RecordWriteError` from `record_dsn()` has no SQLSTATE or chain, so the REASON token already names the whole fact, and that divergence guard holds none on the far side of the write; `journal_collision` deliberately states none either — its REASON token already names its class — while the SDK's own writer (`sdk.py`, the capture path's three reasons) forwards the class of its caught exception — so `{}` here means **no counted refusal stated a class**, never "the writes were healthy": read it BESIDE `record_write_failures`, which is the total, and `{"journal_collision": 3}` beside `{}` is three collisions, not three mysteries. A cause set is the innermost CODED frame's `class/SQLSTATE` — or, when no frame in the chain carries a code, the innermost frame's own class name — and is open-ended, which is why this is a capped in-process map and not a metric label (the OpenTelemetry rule: exception attributes belong on span events, not in metric labels). ⚠️ All three are `null` (never `{}`) when the snapshot could not be read |
   | `record_writes_applied` / `record_last_write_at` | **the positive channel (#9548)** — the number of live record writes THIS PROCESS has committed since it started, and the instant of the last one (ISO-8601 UTC). This is the field that answers *"is the record actually writing?"* on its own: `record_write_failures: {}` is equally consistent with "writes are landing" and with "no write has ever reached the seam", which is how #9548 was closed on an empty object and reopened. Read it **before and after** a capture: an unchanged count means nothing was written, whatever the failures object says. ⚠️ The two `null`s mean DIFFERENT things and `counters_error` is what separates them: for `record_writes_applied`, `null` = the counter could not be READ (so a `.get(…, 0)` must not turn an unanswered read into the never-writing finding), while for `record_last_write_at`, `null` = this process has not committed a write since it started, and it is also `null` on an unread snapshot. ⚠️ Two honest limits: they are in-process, so they reset on deploy/restart (`record_last_write_at` is how you date them), and a non-zero value claims *a transaction committed in this process*, not *how many rows landed* — the SQL row count below is still the witness for rows |
   | `degraded` / `degraded_reasons` / `refusing` | **the record's own verdict, and the field to read first** (#10185, #10620). `degraded`: `null` = not evaluated, because the counter snapshot could not be read (see `counters_error`) or the verdict itself could not be read (see `refusal_error`); `false` = no armed write was refused inside the window; `true` = **rows were dropped in the last `RECORD_REFUSAL_WINDOW_SECONDS` (5 min)**, and it flips `status` to `degraded`. `refusing` names *what* is refusing and *how long ago*: `{"reason": …, "age_s": …, "durability": …, "cause": …}` (four keys since #12822), or `null` = nothing is refusing. ⛔ The **third key is `#14860`**'s: the CLASS of the newest refusal (`lost` / `lagging` / `unstated`, the same closed set as `record_write_failures_durability`), so the verdict itself says whether the rows are recoverable — `degraded_durability` beside it is the same fact published on the bool's own row, and both are `null` when nothing is refusing or the verdict could not be read. ⛔ The **fourth key is `#12822`**'s: `"cause"`, the newest refusal's failing class + SQLSTATE (`"AdminShutdown/57P01"`) — the SQLSTATE is present only where that frame carries one, so a bare `"OperationalError"` is a STATED cause, not a missing one — or `null` when the arm that refused STATED no class — it held no exception in scope (a position refusal, a refused tenant), or its silence is deliberate (`journal_collision`, whose REASON token already names it, or the door's `malformed_dsn` arm — #16159; the SDK's own writer forwards its cause) — `null` there means "the site named no cause", never "healthy". `degraded_cause` beside it publishes the same fact on the bool's own row (read with `.get`, so a monitoring stand-in answering the pre-#12822 **dict** — one with no `cause` key — cannot turn this liveness read into a `KeyError`; the 3-long *stamp* is a different guard, taken inside `record_refusing` itself), and both are `null` when nothing is refusing or the verdict could not be read. ⛔ The key is **ABSENT** when the verdict could not be read (`refusal_error` non-null), deliberately: absence and "not evaluated" are one fact, so a consumer must never read a missing key as "nothing is refusing" — the same rule `degraded: null` follows, one field over (#10648 review P3). `degraded_reasons` carries the reason behind that verdict with its cumulative count, and `degraded_durability` names the CLASS of the newest refusal (`lost` / `lagging` / `unstated`, #14860) so a red deployment says whether the rows are recoverable without a second read — `null` when nothing is refusing. ⛔ **The verdict is WINDOW-based, not a fold over the counters** — #10185 measured that folding `any(record_write_failures)` pins a deployment `degraded` for the life of the process after one transient refusal (and an always-red flag is one an operator ignores), while a restart reads `ok` with the rows still missing. So it CLEARS on its own after a quiet window, with no restart and **no counter reset or hidden** — read `record_write_failures` for the history, `degraded`/`refusing` for *now*. The vocabulary is EIGHT values, and **not all are replay-healable**: `write_failed` (the record was unreachable, or a statement failed — a replay heals an OUTAGE and RE-FAILS a statement that failed on the record's OWN data, such as a CHECK: fix the producer's data or the constraint there, #13207), `plan_refused` (the PROJECTOR could not BUILD a plan for this record at all, so NO statement ran: an undeclared/refused record type, a carrier with no snapshot, an unusable key or endpoint, a caller watermark the projector refuses — **replay re-refuses**, so the remedy is the PRODUCER or the RECORD, never a replay — and the rows it already cost are healed by a JOURNAL fold (`tools/record_runner.py plan --from-checkpoint` then `apply --acknowledge-plan N`), not by replaying the record. ⛔ **A JOURNAL fold on the JOURNALED arm only**: on the RECORD-ONLY arm (`journal_skipped`, a cut-over graph — #14002) NOTHING was journaled and the write reached NEITHER store, so there is no line for a fold to read and the remedy is a RE-EMIT from the producer (`live_write`'s own wording for the same state; `record_writer`'s WARN branches on the flag for exactly this reason). ⚠️ The fold plans through the same `replay_plan`, so it re-refuses IDENTICALLY until the cause is fixed — it heals the rows a fixed cause left behind, and is not a way past the refusal. ⛔ A STATEMENT that failed to EXECUTE — a CHECK constraint such as #13207's `chk_point_baseline_complete`, a driver error, a connection dropped mid-transaction — is NOT this token and stays on `write_failed`: the store was reached and asked, and so is every refusal raised AFTER the plan was built (the tenant-GUC read-back, a connecting role that bypasses RLS, the cutover guard's own failed `SELECT`) — those are DSN/role facts, which is why the classification is the plan-build PHASE and not the exception class. ⚠️ **ONE SUCH REFUSAL IS A DEPLOYMENT FACT AND STILL LANDS HERE**: a record schema that is not on disk (`the record schema is not on disk — no CREATE TABLE found for …`) raises INSIDE the plan build, so that `plan_refused` reading is fixed by a **redeploy / wheel with `record_migrations`**, not by a change to the producer; #11783 split it out of `write_failed` after 182 shape-refusals read exactly like a transport outage while every database probe was healthy), `circuit_open` (replay heals), `no_tenant` (heal the tenant resolution, then replay), `malformed_dsn` (fix the value); but `journal_collision` (the position row holds something this write cannot index: a DIFFERENT record type, a DIFFERENT capture time, an identity the surviving row CONTRADICTS even at the SAME instant, or a `ts`-less write whose capture time cannot be compared at all (so a re-derived catch-up write is refused too) — #9318: a replay **re-raises**, so the remedy is journal identity in the key, #12894. ⚠️ NOT raised for DRIFT: the same record type at the SAME capture instant with a re-derived payload whose identities do NOT contradict (`agrees`, `one_sided`, `none`) is read as this record's own drift and is SILENT — no exception and **no `journal_collision` counter** — so an operator hunting a counter for that shape will find none; it is a stated admission in `JournalPositionCollision`, not an outage), `no_journal` (armed with **no journal** — no source exists, **no replay can heal it**), and `seam_unimportable` (the record module could not be imported, so the seam never ran) are fixed by their own cause, **not** by a replay. ⛔ Which means a pair naming **CONTRADICTING** identities is refused at the SAME instant — the contradicting-identity arm in the parenthetical above (an equal instant is a coordinate, not identity: it is a second record there, or this record re-keyed since, and the message names both) — so that pair is fixed by neither a replay nor the drift admission described in this cell. ⚠️ `record_non_journal_skips` and `record_position_unproven` are deliberately NOT folded in: those are healthy declines and self-healing skips, not lost rows |
   | `cache_leg_failures` | **the CACHE half of the write, which nothing used to measure (#12943)** — how many times THIS PROCESS has built an SDK whose cache is *not the record's store*: a record **armed** (`TORTOISE_RECORD_DSN` set) with **no shared cache** (`TORTOISE_DB_URI` unset), so the write lands in Postgres and the cache beside it is a local file in the container. There is no graph-binding condition — the count also rises for a construction that binds no graph (`_registry_anchor`, a read-path `_data_sdk`). ⛔ **A non-zero value does NOT flip `status`/`ok`, and is deliberately not in the EIGHT-value `degraded` vocabulary above:** #10185 ruled the verdict window-based over rows actually DROPPED, and a split cache drops no rows — it strands them in a store the record is not in. Read it as HISTORY beside `record_write_failures`, not as a verdict; `degraded` stays the field that answers *now*. ⚠️ **The unit is SDK constructions, not writes**, so it is NOT comparable with `record_writes_applied` beside it: the store choice is made once per construction, and `_data_sdk` serves reads through the same path. **`{}` here is the healthy answer and means no split was FOUND, never that a write happened — and it is a PRESENCE test on `TORTOISE_DB_URI`, so a cache on a localhost/sidecar host is NOT counted (the predicate cannot see locality; #12943's docstring names it).** ⛔ Read it on the process that PERFORMED the write: a process with a shared cache reports `{}` by construction, so the app's `0` says nothing about the worker whose writes are stranded — and the split is per PROCESS, not per deployment (a write from a process with no `TORTOISE_DB_URI` files truth in the shared Postgres and cache in a local file). Two remedies, one per deployment shape: set `TORTOISE_DB_URI` to the shared cache, or — for a genuine single-tenant self-host — declare `TORTOISE_RECORD_SINGLE_TENANT=1` with the org/graph pair and treat the local cache as intended. The same fact is logged as a one-per-process WARNING naming both variables. `null` = the counter could not be READ |
   | `counters_error` | why the counter snapshot could not be read, or `null`. Kept apart from `error` so the pairing above stays true; non-null also flips `status` to `degraded` |
   | `refusal_error` | why the **refusal verdict** could not be read, or `null`. Kept apart from `error` for the same reason as `counters_error`, and one field further: `error`'s remedy is "fix the DSN", which is the wrong row for an unreadable process global. When it is non-`null` the verdict was NOT EVALUATED, so `degraded` is `null` — never `false`, which would claim "nothing is refusing" about a read that never happened. Non-null also flips `status` to `degraded` |
   | `record_projection_worker` | ⛔ **published by `monitoring.metrics()`, NOT by this `record` block** — `_record_health` does not carry the key and the hosted app has no `/metrics` route, so a bare `curl /health` does NOT show this lag channel. On hosted the reader is the MCP `tortoise_graph_overview(section="health")` tool, which returns `metrics()` including this key (the retired name `tortoise_health` still answers as an alias; `graphs:read` — and that is an AUTHENTICATED `/mcp` call, unlike the unauthenticated `/health` read this section leads with); the choice between republishing it into the `record` block and documenting it as an MCP-only reading is recorded on #14185. **The record's fold on its OWN loop (#14185)** — the LAG channel, and the one that answers *"is the record BEHIND the journal?"*, which no counter above can: a record queued and not yet folded was never lost, so `record_write_failures` correctly stays `{}` through a long lag. Carries `armed` (`true`/`false`; `false` means the loop is NOT armed in this process, so the gauges beside it are a leftover from an earlier arming (or never moved), and not a live reading; `null` on a payload that could not be read, where `error` names `projection_worker_unimportable`, AND the five keys after it are ABSENT rather than `0` — absent ≠ zero, the #9548 rule this table states for `degraded`), `queue_depth` (record projections still OWED — queued PLUS the one being folded, so a wedged fold never reports `0`), `pending_positions` (the same lag in POSITIONS, the process-side reading of `record_reconcile`'s `unprojected_journal`), `oldest_pending_seconds` (the same lag in TIME — the only figure that separates a fast burst from a wedged fold, and computed at COLLECT, so it stays truthful while the loop that would push an update is the blocked thread), `failures` (deferred projections that did NOT write a row, BY reason — raised, answered nothing, or refused; the journal holds the line, so a replay re-creates the ROW with no DERIVED `embedding` (`object`/`subject` only; a vector the line CARRIED survives on `point`/`source`/`event` — see `tortoise/projection_worker.py`'s module docstring)) and `inline_fallbacks` (writes that folded on their OWN thread because the queue was full, the worker was stopping, the record could not be copied for the queue, or the submit faulted before it could queue — a slower ack, never a dropped record). ⚠️ `failures: {}` says no deferred projection failed; it does NOT say the record is caught up — `queue_depth` / `pending_positions` / `oldest_pending_seconds` are the fields that answer that, and all of these describe THIS PROCESS — the counters reset on restart, and the gauges describe a queue that does not survive one |
   | `tenancy_error` | why `single_tenant_declared` could not be read, or `null`. `false` is the SAFE answer (multi-tenant), so a swallowed read would look like a pass; non-null also flips `status` to `degraded`, and `error` stays `null` |

   ⚠️ A value that is SET but **blank** (`TORTOISE_RECORD_DSN="   "`) reads as
   `armed: false, error: null` — the default-off state. That is
   `record_dsn()`'s documented `blank ⇒ None` rule, not a gap here: blank is
   unarmed by decision, so `fly secrets list` (name only) is the read that tells
   you a name exists at all.

   ⚠️ `armed: true` is **not** "the database answers". It means the value is
   present, well-formed **and names a host** — the one unusable shape decidable
   without a connection. A dead host, a paused project and a wrong password all
   still read `armed: true`.

   ⛔ **`record_write_failures: {}` is NOT evidence that a row was written.** The
   three failure/decline counters cannot show it on their own, so an
   armed-and-writing deployment and one that has never written a row both read
   `{}`. A zero there can only ever falsify "writes are failing"; it cannot
   confirm "writes happened". **The positive witness is
   `record_writes_applied`** (added for exactly this, #9548): it counts writes
   this process COMMITTED, so a delta across the capture is the presence reading
   item 1 below asks for. Indicator (b) of #9548 (`record_write_failures` = 0)
   is therefore read as **the pair** — a rising `record_writes_applied` with no
   growth in the failures, beside the SQL row count in “No unexpected failure”
   below for how MANY rows landed: a healthy-looking counter with no new
   `journal_event` / `point` row is the R1-without-R2 state, not a pass.

1. **The failure log line** — every WARN-level non-write is logged with its reason
   (`tortoise/record_writer.py`: `malformed_dsn` / `no_tenant` / `circuit_open` /
   `write_failed` / `plan_refused` / `journal_collision`), and this needs no auth.
   ⚠️ **FOUR readings are not in this grep.** (a) The `no_durable_journal` decline — logged at **DEBUG**, under a
   *different* prefix (`the record write was declined (no_durable_journal)`,
   `record_writer.py`), because it is the healthy M2 path and not a failure.
   (b) The once-per-window `position_unproven` WARN — `no layer-1 position row
   for this record (position_unproven)` (`record_writer.py`), emitted when the
   journal append **SUCCEEDED** but the seam could not prove the record's position —
   so the **live** pass writes no layer-1 position row (**a later replay re-numbers the
   SAME journal and heals it**, which is why this is a warning and not an outage).
   It is a real non-write under the OTHER prefix,
   it repeats at most once per window, and it is exactly the line that item 2's
   `record_position_unproven` counter is counting — grepping only the
   `did not happen` prefix for it returns nothing.
   (c) The tenant-RESOLUTION faults — four MESSAGES, none of which this grep
   matches (`tortoise.hosted_api`'s fail-soft path, #5148):
   `could not resolve the record tenant for this request`
   (`_resolve_record_tenant`, the per-request lane),
   `could not resolve the DEFAULT-graph record tenant for org …`
   (`_bind_default_graph_record_tenant`, the seed / indexing lanes),
   `graphs default-row read failed — the record tenant stays unnamed`
   (`supabase_control.default_graph_id_for` — which swallows that exception and
   returns `None`, so on a default-row read fault NEITHER of the two
   `could not resolve` lines above is logged at all), and
   `control-plane offload 'default_graph_row' failed (best-effort, swallowed)`
   (`hosted_api._cp_offload`, the session/JWT lane) — which says what the SEAM
   did, not what the resolver did, so read which of its two outcomes you have.
   The pool REFUSED the submission, or the bound CANCELLED it before any worker
   picked it up: the callable did not and will not run, so no resolver was
   entered and none of the three lines above exists. A plain bound miss on a
   submission a worker already PICKED UP is the opposite case: the seam abandons
   only the await (`asyncio.wait_for` cancels the await, never the worker thread
   — CPython #87185), so that worker still runs the resolver to completion and
   one of the lines above CAN sit beside this warning. (The
   discriminator is the message text, not the logger: the
   SDK's `no_journal` line, from a *different module*, IS in the grep — see the
   ⛔ paragraph below.) The refusal each fault then produces
   (`the record write did not happen (no_tenant)`) IS in the grep, but that is
   the growth, not the fault; read the faults with the `grep -E` in the ⚠️
   `no_tenant` bound below, which matches all four.
   (d) The **`journal_collision`** WARN — message *the record write was REFUSED
   (journal_collision)*, emitted from `record_writer.py` — is a **different**
   prefix again, so the `did not happen` grep returns nothing for it even though
   it is a real refusal on the same channel. It matters most of the four: it is
   the ONE refusal whose remedy is **not** a replay (#12894), so a reader who
   concludes "no non-write happened" from that grep's silence misses precisely
   the case this section's replay advice would mislead them on.
   ⛔ **`no_journal` and `seam_unimportable` ARE in it**, so do not dismiss them
   as "the SDK, not the seam": `tortoise/sdk.py::_record_write_failure` emits the
   **identical** prefix (`the record write did not happen (%s)`) — an armed
   deployment that logs one wrote **nothing**, and a reader told to skip those
   lines would skip the signal this section exists to expose:

   ```bash
   fly logs -a tortoise-y4mjjq | grep "the record write did not happen"
   ```

2. **The counters** — `monitoring.metrics()`, read INSIDE the process that writes
   the rows: the authenticated MCP tool `tortoise_graph_overview(section="health")` on
   the app's `/mcp` mount, which serves `monitoring.metrics()` from the same
   process that writes the rows (the retired name `tortoise_health` still answers
   as an alias), so `record_write_failures` (a `{reason: count}` dict),
   `record_non_journal_skips` and `record_position_unproven` are the live
   FAILURE/decline shape — and `record_writes_applied` (an int) beside
   `record_last_write_at` (an ISO-8601 UTC instant, or `null` until this
   process's first committed write) are the POSITIVE pair in the same dict
   (#9548). Read the failure shape and the positive pair together: the four
   counters are one snapshot, and the pair is what says anything was written at
   all.
   ⛔ Do **not** substitute a
   `fly ssh console -C "python3 -c 'import tortoise.monitoring; …'"` one-liner:
   the counters are in-process memory, so a fresh interpreter answers **0**
   unconditionally — a worse false pass than the 404 above.

**The SQL half, read honestly.** Capture one session, then on the record project:

```sql
select count(*) from journal_event;  -- >0 after a capture THAT JOURNALED one
select count(*) from point;          -- >0 when the capture added points
```

⚠️ A pure **`capture_session` capture can legitimately add NO row** (the hosted lane's
handler; the same-named SDK method lost its public name to #4282 (the body survives as
`_capture_session`) — the M2 lane it drove is
still reached from the hosted path): its extracted
records go through the M2 lane, whose log is `_InMemoryEventLog` — *not* a journal
by design — so the seam DECLINES the write (`durable=False`,
`record_writer.write_live_record`) and counts it on
`record_non_journal_skips{reason="no_durable_journal"}`, never on the failure
counter (#9231: a decline loses nothing, so a replay owes nothing). The
row-producing path is a **durable journal lane** — the per-graph SDK writes whose
journal lives under `TORTOISE_EVENT_LOG_BASE_DIR=/data/events` (`fly.toml`). So a
`0` here means *"this capture took the non-durable lane"*, not *"the record is
broken"*; the seam reads above are what decide.

**The pass bar is NOT "the counter is 0".** These readings are expected on an
armed deployment, and none of them is a failure of *arming*:

- `record_non_journal_skips{reason="no_durable_journal"}` **grows** — that is the
  M2 capture lane declining, by design (above).
- `record_write_failures{reason="write_failed"}` **may grow by the one named
  #9264 refusal**: a `session` record whose `capture_redactions` is an integer into
  a `jsonb` column is refused with `DatatypeMismatch` and **counted**
  (`08-hosted-prerequisites.md` §A8). That disagreement is **FIXED in the tree**
  (#9264, closed by `20261022000001_record_session_capture_redactions_integer.sql`,
  which narrows the column to `integer` and deletes the tolerance pin) — but the
  migration reaches the project only when **R2** lands it (`supabase-deploy.yml`,
  `workflow_dispatch`), so this is a **migration-ordering** baseline, not an open
  bug: expected while R2 is unapplied, and a **real arming failure** once it is.
- `record_position_unproven` **may be non-zero** — a DURABLE journal whose append
  could not prove the record's position writes no layer-1 row (a replay heals
  it). It is the one key that says *"layer 1 is behind the journal by N
  records"*; it is **not** a write failure and must not be read as one, but it
  must not be silently ignored either.

So the bar has **two parts, and BOTH are required**:

1. **Something must have APPEARED.** ⛔ **An all-empty reading is NOT a pass.**
   When the seam is unarmed, `write_live_record` returns *before counting
   anything* — nothing on any record counter, nothing in the WARN log — which is
   **byte-identical** to a healthy zero. So **read every record counter BEFORE
   the capture and again after**: presence and growth are the *difference* between
   the two reads, never an absolute count (a `write_failed` left from earlier in
   the process's life is not this capture's reading). After the capture, require
   at least one reading **before** you interpret anything: a **delta on
   `record_writes_applied`** (the positive witness, #9548 — this one alone says a
   transaction committed), any reason on
   `record_write_failures`, any reason on `record_non_journal_skips`,
   a non-zero delta on `record_position_unproven`, or a new `journal_event` / `point` row
   on the record project. ⚠️ **The capture that proves presence must be a
   JOURNALING one** (a per-graph SDK write whose journal lives under
   `TORTOISE_EVENT_LOG_BASE_DIR=/data/events`). A `capture_session` capture cannot
   prove it (the hosted handler; the same-named SDK method was deleted by #4282): its
   records take the M2 lane, where `write_live_record` returns at
   its `if not durable` branch — **before any tenant resolution, before the
   breaker, before a socket is opened** — so it grows
   `record_non_journal_skips{no_durable_journal}` even when the DSN is armed
   against nothing, and would satisfy this item on a deployment that can never
   reach Postgres. The bullets above say what the two expected reasons mean; for
   any other reason, its counting site in the code is the authoritative statement
   of what it means.

   **If nothing appeared at all, do not conclude the record is healthy.** An
   empty reading has more than one cause and does not say which; take the
   journaling capture above and read again before drawing a conclusion.
2. **No unexpected failure.** *Then*: **no growth in a reason other than the
   documented #9264 `write_failed` refusals, and none at all for `no_tenant`
   (the capture's OWN — see the ⚠️ bound below) / `malformed_dsn` /
   `circuit_open`.** ⚠️ **That `write_failed` exemption is
   BOUNDED**: it covers only the #9264 `DatatypeMismatch` refusals that recipe 1
   actually shows, and only until the R2 migration above is applied — afterwards
   **every** `write_failed` is unexpected — and a new `journal_event` / `point` row must still appear.
   The R1-without-R2 state writes nothing and counts only `write_failed`, so it
   satisfies item 1's *any reason* clause and the exemption above — **a
   deployment that writes no row at all is not passing this bar, whatever the
   reason breakdown says.** None of those three is an exemption of its own —
whether a `no_tenant` growth is the capture's OWN is decided by the ⚠️ bound
below: `no_tenant` = the request carried no tenant, **or** a tenant that was not a full
org/graph pair, `malformed_dsn` = the value failed `record_dsn()`'s own checks —
it does **not start with** `postgresql://` / `postgres://`, or it names no host,
or it carries raw whitespace (`record_backup.libpq_env` refuses the same
hostless shape for the same variable, because libpq would otherwise fill the
host from `PGHOST` or a local socket). Nothing else is parsed: a wrong
password, a paused project or an unknown database all get past `record_dsn()`
and surface as `circuit_open` / `write_failed` instead, `circuit_open` = a recent
connect FAILED (wrong host/password, project paused, network) — i.e. the
"set but unreachable" state this section exists to catch. All of them are logged
(recipe 1) and counted (recipe 2), never raised — an armed write that did not
happen lands in those two channels rather than in a red deploy, which is exactly
why the two recipes above are the verification and the deploy status is not.

   ⚠️ **The `no_tenant` arm is BOUND to the proving capture, not to the process.**
   `no_tenant` is ALSO the designed outcome for a credential that names no graph
   **the record can key on**: the self-host registry lane
   (`record_writer.record_tenant_for` returns `None` by design, #9188/#9192), not
   a regression.
   ⛔ A session/JWT credential and an OAuth `oat_` token are **NOT** one of those
   sources, and since #10046 that class is gone — so do NOT read either as one.
   `hosted_api._session_user_org` and `oauth.resolve_oauth_access_token` put the
   org's active `kind='default'` row id on the credential as `default_graph_id`,
   exactly as `resolve_api_key` does, and `record_tenant_for` names it. So on the
   hosted REST, MCP and OAuth lanes a `no_tenant` from either means the default
   row could not be NAMED (absent, tombstoned, another org's, unreadable) or the
   tenant read was lost — a **fail-and-fix**, not a designed state (#10046).
   ⚠️ An **org-wide API KEY is NOT one of those sources** since #10025:
   `resolve_api_key` puts the org's active `kind='default'` row id on the
   credential as `default_graph_id` and `record_tenant_for` names it, so an
   org-wide key reaches `no_tenant` **only** when the control plane could name no
   such row (absent, or the `default` sentinel) — **or** when the resolution
   itself faults, since the fail-soft resolver below turns any exception into
   `None`. Counting org-wide keys as designed residue would excuse real growth.
   ⚠️ The **onboarding-seed and background-indexing runners are NOT one of
   those sources either**, since #10087: they build their own SDK and never see
   the request's credential, so they carry the org's DEFAULT-graph tenant from
   their own construction site — bound by
   `hosted_api._bind_default_graph_record_tenant` (#10047) from the SAME
   `kind='default'` `public.graphs` row an org-wide key is named from. A
   `no_tenant` from one of those lanes is therefore a control-plane fault (no
   nameable default row), i.e. the same fail-and-fix as an org-wide key; listing
   them as designed residue is the fail-open read this bound exists to close.
   These counters are **process-global**, so a before/after delta also covers
   whatever else the process served: ordinary traffic on a healthy armed
   deployment can grow `no_tenant` with nothing wrong. ⛔ **That excuse covers
   `no_tenant` and nothing else.** `circuit_open` reads a process-wide breaker
   and `malformed_dsn` a process-wide setting, so a growth in either is a
   statement about the PROCESS and not about which caller met it: other traffic
   cannot excuse it, because that other traffic runs behind the SAME breaker and
   the same DSN. Only `no_tenant` is per-credential, which is why it is the one
   arm this bound qualifies. So make the capture
   **graph-bound** — a graph-bound **control-plane** credential cannot land in
   `no_tenant` except when tenant resolution itself faults
   (`hosted_api._resolve_record_tenant` is fail-soft, #5148: the fault is logged
   as "could not resolve the record tenant" and that write then counts
   `no_tenant`). The self-host registry lane above is the one graph-bound key
   that resolves through no control plane, so its writes are counted there
   **unless the process has declared the single-tenant pair** — see the #9192
   cross-tenant note below for what that declaration may and may not cover.
   Treat `no_tenant` growth as the residual it then is: it is a fail-and-fix
   only when the capture ran **unbound**, when item 1's row did not appear, or
   when the capture's credential was refused a tenant the record CAN key on.
   That last arm has THREE readings, because it has three causes; read all THREE
   before you call the growth other traffic:
   - **A resolution FAULT** logs one of FOUR messages (recipe 1's exclusion (c)
     above) — **recipe 1's grep does NOT match** (it greps
     `the record write did not happen`) any of them, so read the faults with
     `fly logs -a tortoise-y4mjjq | grep -E "could not resolve the record tenant|could not resolve the DEFAULT-graph record tenant|graphs default-row read failed|default graphs? row NOT minted|control-plane offload 'default_graph_row' failed"`.
   - **No nameable default row** (absent, inactive, or the `default` sentinel)
     is also a refusal of a tenant the record CAN key on, so it is a
     fail-and-fix as well — and on the seed / indexing lane it logs **NOTHING**
     at all: `hosted_api._bind_default_graph_record_tenant` returns without a
     word when `default_graph_id_for` yields no row, whose only other caller-side
     trace is the mint failure. So an **empty read of that grep does not clear
     this arm** — read the org's `kind='default'` `public.graphs` row itself
     before calling the growth other traffic: its `status` must be `active`, and
     its `id` must be a real `g_<hex>` (the `default` SENTINEL is a pre-#10025
     id value, never a row NAME — the minted row is named `default`, so the name
     tells you nothing here).
   - **A resolution ABANDONED at the seam** is the third cause, and it is the one
     the row reading above CANNOT clear. `hosted_api._cp_offload(... ,
     op="default_graph_row", best_effort=True)` logs
     `control-plane offload 'default_graph_row' failed (best-effort, swallowed)`
     and then normalizes either return to no tenant, so the capture counts
     `no_tenant` either way — but the warning names TWO outcomes, and only one of
     them means the resolution did not happen, so read which one the log line
     describes before you read the row. If the pool REFUSED the submission, or
     the bound CANCELLED it before any worker picked it up, the resolution
     **never ran**: no resolution line above exists, and the `kind='default'` row
     the reading above inspects is **untouched and healthy** — it is `active` and
     carries a real `g_<hex>` id — so that reading PASSES while the capture still
     counts `no_tenant`. If it is a plain bound miss on a submission a worker
     already PICKED UP, the opposite holds: the seam abandons only the await
     (`asyncio.wait_for` cancels the await, never the worker thread — CPython
     #87185), so that worker still runs the resolver to completion. A resolution
     line above CAN therefore sit beside this warning — and this lane's resolver
     is `default_graph_id_for_credential`, which **mints on a miss**, so the row
     the reading above inspects may have been CREATED by the very resolution the
     seam stopped waiting for. What makes both branches this cause, and what the
     row reading cannot see, is that the tenant id is discarded at the caller
     either way (`hosted_api` assigns `org["default_graph_id"]` only for a
     `str`). `best_effort=True` is
     there precisely so an offload hiccup does not 503, so this is expected
     traffic on the session/JWT lane — and the growth is still the deployment's
     (control-plane saturation, or a refused submission), never another tenant's.
   ⛔ **Do not try to attribute that growth per request from the log.** The line an
   unbound capture produces carries the env-pair diagnosis and **no** request
   identity and no record type — and `no_tenant` has a second emission, for a
   malformed CARRIED tenant, that echoes only that pair — so the log cannot tell
   two requests apart. (Of the six `record_writer` reasons, only `malformed_dsn`
   and `no_tenant` carry no record type: `circuit_open`, `write_failed`,
   `plan_refused` and `journal_collision` all name it, and the SDK's `no_journal`
   line names the record type inside its exception text.)
   A bar that required per-request attribution would be unexecutable and would
   red a healthy deployment by default. The route is never
   `TORTOISE_RECORD_SINGLE_TENANT`, which the #9192 cross-tenant note below
   forbids.

⛔ **Do NOT put it in `fly.toml`'s `[env]`.** A DSN carries a password, so a
versioned `[env]` entry is a committed credential; and a Fly **secret** shadows
`[env]`, so the versioned value would not even be what the app reads. The
provenance gate refuses the `fly-toml-env` route for exactly this name
(`.github/scripts/fly-managed-secrets.txt`).

⛔ **Do NOT set `TORTOISE_RECORD_SINGLE_TENANT`** (nor the
`TORTOISE_RECORD_ORG_ID`/`TORTOISE_RECORD_GRAPH_ID` pair) on this app. The hosted
lane is **multi-tenant** and carries its tenant **per request**, which always
wins; env is process-global, so the pair is only correct on a single-graph
deployment. Unset is the fail-closed default: the pair is then IGNORED. Setting
it here would either be refused (`no_tenant`, if the declaration is absent) or
file every tenant's rows under one graph (#9192) — a well-formed row under the
wrong organisation, which nothing downstream can detect.

**Related, and out of scope here:** landing the record's *schema* on the project
is R2 (`supabase-deploy.yml`, `workflow_dispatch` only); the two
schema↔producer disagreements are R4 — #9264's is **fixed in the tree**
(`20261022000001`, live on the project once R2 applies it) and the one remaining
tolerance is `point.search_keys` — and **the record's own backup is
`record-backup`** (R9, §3.5): it does **not** use the app-role
`TORTOISE_RECORD_DSN` — arm `TORTOISE_RECORD_BACKUP_DSN` with a role that
bypasses RLS (the table owner / `postgres`, or `service_role`) and a **direct**
(non-pooler) host (`db.<project-ref>.supabase.co:5432`), never the pooler value
§"The value" prescribes for the app. The verb refuses a pooler host
(`record_backup.require_direct_dsn`, exit 2) — a dump/restore session loses its
session state through a transaction pooler and the artifact can come out
silently short — and refuses a role that cannot bypass RLS
(`record_backup.require_bypassing_role`, exit 2), which includes the app role
`tortoise_record_app`; see §3.5 preconditions 1-2.

### The record's connecting role (R6 decision, 2026-10-22, #9554)

> ✅ **Its steps 1 and 2 are AUTHORISED as of 2026-11-03** — the `#9548` owner ruling of 2026-11-01
> that postponed them was **superseded** (AUTHORISED box in [Arming the Postgres record](#arming-the-postgres-record--tortoise_record_dsn-epic-7879-r1-9548)
> above). Read that box before acting here. What is now true: the **role** decision
> (`tortoise_record_app`, `NOBYPASSRLS`, never `postgres`/`service_role`) stands unchanged and is what
> any arming must obey; the **DSN is already armed**; and step 1's `ALTER ROLE … LOGIN` is still a
> *provisioning* act on the hosted project — permitted now, but the 2026-11-03 procedure puts a
> **verified backup first**, and that is the blocking precondition today (no backup credential).

The Postgres record's tenancy boundary is **row-level security**, and it is enforceable only if the
application path connects as a role that does not bypass it. The role, the policies and the reason
are decided in
[`docs/epics/2026-10-10-7879-postgres-record/09-record-tenancy-decision.md`](epics/2026-10-10-7879-postgres-record/09-record-tenancy-decision.md);
this section is the **operator procedure** that goes with it.

**The split.** Migration `20261025000001_record_tenancy_role_and_guc.sql` creates the role
(`NOLOGIN NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE`) and grants it the record tables'
`SELECT/INSERT/UPDATE/DELETE` — except the append-only `public.journal_event`, which is
`SELECT`/`INSERT` **only, by design** (the audit trail's single deletion path is a GUC the boundary
role must not be able to reach; the posture suite pins the narrow grant) — `USAGE` on
`public.relation_id_seq` (the IDENTITY sequence — a table
`INSERT` grant does **not** confer `nextval`, and without it every `relation` insert raises
`permission denied for sequence relation_id_seq` and aborts the whole replay transaction), plus a
`*_app_tenant` policy on each. It ships **no password** — a credential in a migration is a secret
in git, re-minted on every deploy.

**1. Give the role a login credential, once, out of band** (SQL editor as `postgres`; `\password`
keeps the plaintext out of the statement and off the logs):

✅ **AUTHORISED (2026-11-03) — AND ALREADY SATISFIED, which this note previously denied.** The role
was granted `LOGIN` and its credential provisioned out of band on **2026-10-26** (`#9548` comment
`6407834085`: `tortoise_record_app.<ref>` as `LOGIN NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE`,
with that lane verifying the boundary by connecting **as** the role). The migration itself ships
`NOLOGIN` (`supabase/migrations/20261025000001_record_tenancy_role_and_guc.sql`: *"`LOGIN` and setting
its password is an OPERATOR act, done once"*), so the measured `LOGIN` state **is** proof this step ran.
⛔ **The `22P02` write failures are NOT a second, independent proof of it** — this note used to say they
were: an invalid-JSON cast fires for any **non-bypassing** role — `scope_connection()` refuses `postgres`/`service_role` before the first statement, so those never reach the cast — so it proves the role PASSED the posture gate and an `INSERT` was attempted, never WHICH non-bypassing role made it.
⚠️ **So do NOT re-run it casually:** `\password tortoise_record_app` **rotates the live credential
that the deployed `TORTOISE_RECORD_DSN` names**, and the GitHub secret **and** the Fly secret must be
re-set with the new value in the same change, or the record stops authenticating. Keep this step as
the rotation / re-mint reference, not as a pending task.

```sql
ALTER ROLE tortoise_record_app LOGIN;
\password tortoise_record_app      -- psql; or set it from the dashboard/your password manager
```

**2. Arm the DSN** (R1) with that role — for the shared pooler this is
`<role>.<project-ref>` as the user. ✅ **Authorised (2026-11-03) — and ALREADY DONE**: `/health` reports
`"record":{"armed":true,…}`. The 2026-11-01 postponement this note used to cite is superseded (see
[Arming the Postgres record](#arming-the-postgres-record--tortoise_record_dsn-epic-7879-r1-9548)).
This text is the DSN's *shape*, which no ruling changed:

```text
TORTOISE_RECORD_DSN=postgresql://tortoise_record_app.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require
```

**Why not `postgres`.** The `postgres` user is the **table owner**: owners bypass RLS (unless
`FORCE ROW LEVEL SECURITY` is set) and a superuser bypasses it regardless, so that DSN would make
§4's *"rows scoped by tenant via row-level security"* false for the only path that writes customer
data — while every RLS artifact stayed in place looking true. `service_role` is `BYPASSRLS` for the
same reason. Both remain correct for what needs them: schema, the **database-level** backup/restore
(R9 — `pg_dump`/`pg_restore` of the Postgres record, which must use the **direct** connection, never
the pooler), and the org-erasure RPC. ⚠️ **Not `tortoise record-restore` (R8)**: that verb is not a
`pg_dump` — it *reads* the record through the read door (`cache_projection.read_record_view()`), so
the role gate refuses a bypassing DSN exactly as it does for the write path. Its DSN is the app
role; see §9.

**3. Pooler mode does not change the answer.** Port `5432` is the shared pooler in **session** mode,
`6543` is **transaction** mode. `record_projection.replay()` sets the tenant GUC
**transaction-locally** (`set_config('app.current_org_id', $1, true)`) as the first statement of the
write, so it never depends on a session surviving a pooler: moving the DSN between modes needs no
code change. ⚠️ A **session** `SET` would be wrong in both directions — dropped between transactions
on `6543` (a silent zero-row read) and carried onto a pooled connection reused by the next tenant on
`5432` (another tenant's rows).

**If a record read ever returns nothing**, check `current_setting('app.current_org_id')` first: a
missing GUC reads as **zero rows and no error**, while an unscoped **write** raises `42501`. The
asymmetry is deliberate and pinned in
`supabase/tests/20261022000001_record_tenancy_posture.sql`. `record_projection.replay()` now also
**reads the GUC back** immediately after setting it and refuses the replay on a mismatch (#9600
review cycle 1), so a connection whose transaction-local set did nothing cannot report a successful
write: without that read-back a patch/delete-only plan would simply affect zero rows. The **read
door** (`cache_projection.read_record_view()`, i.e. `tortoise record-reconcile`) installs the same
scope before its first `SELECT` (#9600 review cycle 2) — before that an ARMED reconciler would have read zero rows under the
app-role DSN and reported every cache key `extra_in_cache` with `missing_in_cache = 0` — the
chokepoint-violation / second-writer signature, not a projection lag — i.e. `exit 3` on a
coherent pair.

**⛔ NEVER GRANT `tortoise_record_app` MEMBERSHIP IN `service_role`, `postgres`, or any role that
carries a permissive policy.** Policy applicability follows `has_privs_of_role`, so membership makes
that role's policies apply to this one — including `service_role`'s `*_service_role_all USING (true)`
— measured on `postgres:16.15`: after `GRANT svc TO app` (the default `WITH INHERIT TRUE`) the app
role saw 2 rows across 2 tenants while `rolbypassrls` still read `false`. Setting `NOINHERIT` on the
role, or granting `WITH INHERIT FALSE`, does stop that policy from applying — which is exactly why
the guard asserts `pg_has_role(…, 'USAGE')` rather than `'MEMBER'` — but neither is something to rely
on, because `INHERIT` is the default on both sides. The boundary is therefore the grants **and** the absence of membership; a role that was
flipped or granted membership must be corrected as an operator, and the migration fails closed when
the applying role cannot re-assert the attributes.

**The code checks all four bypasses on both record doors' connections, and refuses.**
`record_projection.scope_connection()` is what both record doors (the write path and
`tortoise record-reconcile`) call. ⚠️ One reader is outside them and is NOT gated:
`tortoise/record_read.py` takes a caller-supplied connection and installs no scope (#9555's
outstanding read arm), so it is neither refused nor tenant-scoped under this migration. On each connection it sets the tenant GUC transaction-locally,
reads it back, and — on the same statement — refuses the connection when `current_user` is a
superuser, is `BYPASSRLS`, is a **member** of either, or **owns** a record table. So a DSN naming
`postgres` or `service_role` (or `tortoise_record_app` after a mistaken `GRANT`) does not silently
write and read across tenants with the policies unevaluated: the first write or read raises, and
the operator fixes the DSN.
The same refusal covers BOTH read verbs — `tortoise record-reconcile` and `tortoise
record-restore` (R8) — because both read through `read_record_view`. Both fail the SAME way on a
wrong-role DSN, and it is the FIRST thing they do: `scope_connection` raises inside the read, the
verb wraps it as `RestoreUnavailable`/its reconcile equivalent, and both exit **2** (UNAVAILABLE
— no verdict, nothing written) with `the record is unreadable (RecordProjectionError)`. ⚠️ They
never reach the *empty source* refusal (`refuse_unrestorable_source`, exit 3) or the divergence
verdict (exit 3): those are what a correctly-roled but EMPTY record would produce. Read the
exception TYPE as the discriminator — `RecordProjectionError` is a role/scope refusal (fix the
DSN); a driver `OperationalError` in the same message is a transient outage; and
`PlacementTableUnavailable` (#10663) is neither — the placement table could not be resolved (absent
from the package, with no `docs/` in an image; present but unreadable, including bytes that do not
decode; or present but empty — a carrier, or in a checkout the doc itself, that parses to zero rows),
i.e. the INSTALL is broken, and that verb now says so in its own words rather than reporting an
unreadable record.
⚠️ Note `-m tortoise record-restore` behaves as described here, and "read-only" here means
**read-only with respect to the RECORD**: the verb never writes the record — it reads it through
`read_record_view` — but it **REBUILDS the cache graph** from what it read (it WIPES the target
graph before rebuilding), so on a graph it is the destructive operation the guard above is about.
That is also why the scope check is the FIRST thing the verb does: the read phase is refused on a
wrong-role DSN **before** the wipe runs, so a mis-scoped restore touches nothing. The
R8 drill's `--limit` and `--allow-empty` flags apply to a run that HAS read a record.

### Runtime Config (non-secret)

| Var | Default | Effect |
|-----|---------|--------|
| `RESEND_SEND_BUDGET_DAILY` | `100` | In-process hard cap on sends per UTC day (#1138, scope widened #3631 — Resend free tier 100/day). When reached, further **invite, OTP, onboarding and billing** sends are skipped with a loud warning instead of silently 429ing (abuse alerts are Telegram-only, #3639, and consume no slot). Estimate only — resets on process restart. |
| `RESEND_SEND_BUDGET_MONTHLY` | `3000` | Same as above for the UTC month (free tier 3,000/month). |

## Reproducibility Test

Can a fresh Fly.io account + Cloudflare account follow §1 from zero and arrive at the same infra?

- [ ] FalkorDB Cloud instance provisioned, FALKORDB_CLOUD_URI secret set
- [ ] `fly apps create tortoise-y4mjjq` → deploys, health check passes, connects to FalkorDB Cloud
- [ ] `api.premiselabs.co` → resolves, TLS valid, /health returns ok (db: connected)
- [ ] `app.premiselabs.co` → resolves, serves dashboard placeholder
- [ ] GitHub push to main → auto-deploys tortoise-y4mjjq
- [ ] ≥1 LLM provider key in GitHub secrets → deployed to Fly (`fly secrets list -a tortoise-y4mjjq`) → `tortoise doctor` reports `Session extraction ✅` on the app
- [ ] Live `POST /v1/sessions` smoke returns 200 + `extraction_mode: "llm"` (a keyless `"no-provider"`, or `"extraction-disabled"` for a team with extraction off, means turns were stored but extraction was skipped)
- [ ] `fly.toml` declares `auto_stop_machines` / `auto_start_machines` / `min_machines_running` explicitly (no implicit platform defaults) and `fly config show` matches (§6.2)
- [ ] Every machine has its own volume (`fly volumes list` count == `fly machines list` count) — a machine sharing `tortoise_api_data` is impossible and must never be attempted (§6.3)
- [ ] Routing check is `[[services.tcp_checks]]` (kernel-served: **not starved by event-loop/thread-pool scheduling** — it can still fail if the accept backlog saturates) and no `[[services.http_checks]]` entry remains (§6.4)
- [ ] **Loop-liveness precondition satisfied:** the top-level `[checks.loop_liveness]` check (#3447) shipped only after #3062 was deployed and the 9090 port was verified listening **on `0.0.0.0`** — `fly ssh console -a tortoise-y4mjjq -C "grep ':2382' /proc/net/tcp"` showed local address `00000000:2382` (not the loopback-only `0100007F:2382`), and a token-less `/healthz` returned 200 (verified 2026-09-17) (§6.0, §6.4)
- [ ] Top-level `[checks.loop_liveness]` targets port 9090 / path `/healthz`; the listener (`monitoring.start_health_listener`, #3062) binds `0.0.0.0` and `/healthz` returns 503 only for STALE **AND** IDLE, else 200 (§6.4, §6.9)
- [ ] A deliberately failing second `[[services]]` check does **not** de-register the primary service (§6.9 — open until observed)
