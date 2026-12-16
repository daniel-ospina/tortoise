---
title: "#15138 — one over-cap tenant, five write doors, five answers — and one door that was never behind the flag (measured 2026-12-05)"
type: evidence
domain: platform
doc_status: live
created: 2026-12-05
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: Tortoise graph topology, graph_storage allowance gate, per-door write gating, tenant graph lifecycle
aboutObjects: "#15138, #13829, #13989, #13082, #15141, docs/ops/graph-retirement-plan-15138.md"
---

# `#15138` — one over-cap tenant, five write doors, five answers — and one door that was never behind the flag

This is the **live** half of `#15138`'s measurement: not what the store holds
(that is `docs/evidence/15138-topology-census-20261204/`), but **what the
product's own doors do** to a tenant that is over its `graph_storage` hard stop.
Every number below is a response this lane received, or a count the product
reported; nothing is inferred from code alone.

Measured **2026-12-05T05:38Z–05:55Z** from `pi-cell` (cmux), tenant
`3326a01ea34ae595d84de5d8f9`, credential `tt_e7dbea6…` (fleet key, bound to
`g_2b7e4c9d1a6f8035` = `live-v4`) read from `~/keys.env`
(`TORTOISE_MCP_API_KEY`).

⛔ **This corrects the blocker reported by the previous lane.** `#15245`
concluded *"the one hosted credential present … now answers 401 Unauthorized
(`tortoise mcp-status` → `DOWN [auth-rejected]`)"*, i.e. no credential. That is
true of **one** credential and not of the fleet key: `~/.tortoise/credentials.json`
holds `tt_32289f7…` for the unrelated org `a28284790cff` and that key **is**
dead (`401 {"detail":"Invalid API key"}`) — which is exactly what
`mcp-status` grades, because it grades the credential *store* the harness would
load. The fleet key in `~/keys.env` is **valid and writable** (§3). Two keys, two
answers; the lane's conclusion was drawn from the wrong one.

## 1. The tenant, as the product lists it

`tortoise_graph_overview(section="graphs")` (MCP, this credential):

```json
["org_3326a01ea34ae595d84de5d8f9",
 "org_3326a01ea34ae595d84de5d8f9_g_311d79c684de4d0e8953d189ed",
 "team_3326a01ea34ae595d84de5d8f9",
 "org_3326a01ea34ae595d84de5d8f9_g_d99392a8c0334f37be7efd8219",
 "org_3326a01ea34ae595d84de5d8f9_g_2b7e4c9d1a6f8035"]
```

`tortoise_check_connection` — **the same call that reports the storage refusal as
`at_cap: false`** on the other resource:

```json
{"connected": true,
 "graph": {"name": "org_3326a01ea34ae595d84de5d8f9_g_2b7e4c9d1a6f8035"},
 "account": {"org_id": "3326a01ea34ae595d84de5d8f9", "tier": "pro",
             "plan": {"resource": "points", "used": 40622, "limit": 100000,
                      "at_cap": false}}}
```

Key bindings (`GET /v1/team/keys`, 200):

| key | graph | scopes | reads |
|---|---|---|---|
| `tt_e7dbea6…` (this lane's) | `g_2b7e4c9d1a6f8035` (live-v4) | `[]`, `delegation_depth: null` → legacy full access | data plane |
| `tt_a889230…` | `g_2b7e4c9d1a6f8035` | `[]` | data plane |
| `tk_f397e3f…` | `g_2b7e4c9d1a6f8035` | `graphs:read` | data plane |
| `tk_eb30094…` | `g_311d79c684de4d0e8953d189ed` (live-v5) | `graphs:read/write` | data plane (last used 2026-11-17) |

## 2. The cap, in the gate's own words

`POST /v1/points` (REST), this credential, 2026-12-05T05:44Z → **HTTP 402**:

```json
{"detail":{"code":"quota_exceeded",
 "message":"Team graph_storage allowance reached (102 MB on the Builder plan, used 334). … The hard stop is 153 MB measured (1.5x the cap) … it is the SUM across every graph in the account, so a retired or unused graph's bytes count against the working set of the one being written (#13989 — per-graph attribution is not on the ledger yet)). …",
 "resource":"graph_storage","used":334,"limit":153,"estimated":true}}
```

So the meter reads **334 MB** while the store holds **415 MB** across the five
namespaces (293 `live-v4` + 86 `org_{org}` + 36 `team_{org}` + 0 + 0, measured
in-app 2026-12-04/05). The namespace with **no control-plane row** is the
**86 MB** `org_{org}` — invisible to `_sweep_graph_list`, hence to the meter and
to the dump. ⚠️ **The two ledgers do not close exactly, and this bundle says so
rather than asserting an identity:** store − meter = **81 MB** (415 − 334), and
the metered namespaces alone (293 + 36 = 329) are **5 MB** short of the meter's
334. The per-namespace figures are owner-read, rounded, in-app numbers, not the
meter's byte accounting, so a ~5 MB residual between the two is expected; nothing
here depends on it. What is solid is the direction: the meter's total **omits
the unrowed namespace entirely** (~80 MB), so the gate is refusing on an
**understated** figure and correcting it would refuse harder, not softer — which
is why this lane does not touch the meter's scope (plan §1.1: "read the org's
declared storage key" is the rule once the key is correct).

## 3. Five write doors, five answers — and one door that was never behind the flag

All rows are the same tenant, measured in the same minute; the last row (`5b`) is a **correction**,
not a sixth answer — it exists so the door that was wrongly listed in row 5 is visibly accounted for.

| # | door | resource | measured answer |
|---|---|---|---|
| 1 | `POST /v1/points` (REST) | `points` | **402 refused** — `used 334 / limit 153` (§2) |
| 2 | MCP `tortoise_create_entity(type="point")` | `points`, `truth_carried` | **SERVED**, and the **derived-cache fold is DECLINED** (§3.1) |
| 3 | MCP `tortoise_mine_knowledge_from_session(items=…)` | `points` | **refused** — `{"code":-32006, "error":"Team graph_storage allowance reached … used 334 …"}` (verbatim the §2 payload) |
| 4 | MCP `tortoise_session_capture(conversation=[…])` | `sessions` | **NOT refused** — `graph_storage.resources = {"points","documents"}`, so this door is not gated by the storage dimension at all; the call ran into extraction and returned `-32009` (wait-budget, *"the write may still complete"*) |
| 5 | the four lifecycle doors this plan needs (13 handlers take `get_current_org_session`; these are the four that matter here — `PATCH`/`DELETE /v1/graphs/{id}`, `POST /v1/graphs/{id}/promote`, `DELETE /v1/team/keys/{id}`) | management | **403** `dashboard_login_disabled` — `PATCH /v1/graphs/{id}` **measured** (the payload in §4); the other three **403 by code**, not by a second probe: same `get_current_org_session` dependency with `gate_key_login=True` (`hosted_api.py:11852,11892`) |
| 5b | `POST /v1/organizations/{id}/graphs` (graph creation) | management | **NOT probed as a 403** — ⛔ CORRECTED 2026-12-05: it takes `get_current_org_gated`, which never calls the gate (§4.1), so this row was wrong when it listed it with the four |

Doors 1–3 are three different answers to *"may this tenant write?"* from three
doors that all name the `points` resource. Door 4 is gated by nothing. Door 5 is
the one that blocks the retirement the cap needs.

### 3.1 Door 2's proof that the cap is NOT bypassed

`tortoise_graph_overview(section="structure")` before / after probe writes,
which returned real node ids (`1a244bb7819-…`, `…c1ba2-…`, `…c28a7-…`, `…c35c8-…`):

```text
05:47Z  total 28840  operators 6530
        4 × tortoise_create_entity(type="point") → 4 node ids returned
05:52Z  total 28842  operators 6530
```

`total` moved **+2 over five minutes**; the four probe writes added **0** to the
projection and are each readable again by `tortoise_get_entity` (record-served).
⛔ **Which writer produced those 2 is NOT observed here** — the candidate is another
lane's capture (door 4, which does fold), but this bundle measured `+2`, not who wrote
it. The claim this supports needs only the second half: the 4 probes added 0.
That is `#13829` working exactly as designed: a truth-carried door is served, the
graph stops growing, and reads fall back to the record.

⚠️ A further burst of 10 probe creates produced empty responses and is **NOT
counted**: no verdict was observed, so it is reported as unmeasured rather than
as success. Probe content is tagged `[PROBE #15138 …]`, so the record's row count
for `live-v4` moved by the writes that returned ids (4 confirmed) — a later
measurement of "214,810" must be read against that.

## 4. The management set is closed to API keys on this tenant

`PATCH /v1/graphs/{id}` — one of the four lifecycle verbs this plan needs (13 handlers take
`get_current_org_session`; these are the four that matter — freeze, declare, revoke, tombstone),
and the one this bundle probed — answered, verbatim. ⛔ **One payload, four
verbs:** `DELETE /v1/graphs/{id}`, `POST /v1/graphs/{id}/promote` and `DELETE /v1/team/keys/{id}` take
the same dependency with `gate_key_login=True` (`hosted_api.py:11852,11892,22615`), so they are **403 by
code, not by a second probe** — presenting them as four measured answers would break this bundle's own rule (`:18-19`:
"nothing is inferred from code alone"). The key **mint**, `POST /v1/team/keys`, is behind the same gate and is a fifth by-code
verb — named because it is the alternative **plan** §4 Step 3 offers, not because this lane performs it.

```json
{"detail":{"error_code":"dashboard_login_disabled",
 "message":"API-key dashboard login is disabled for this team. Sign in with your
 Tortoise account (GitHub/Google) to manage keys, backups, and billing. API keys
 remain valid for graph operations."}}
```

`GET /v1/team` (the meter/usage overview), refused for a **different** reason —
the key is graph-scoped:

```json
{"detail":{"error_code":"GRAPH_SCOPED_TEAM_SURFACE","message":"Graph-scoped keys cannot access team overview."}}
```

So `teams.dashboard_key_login = false` on this org (`hosted_api._dashboard_key_login_reason`).
It is a per-org flag, it gates **only the key credential** (`_check_dashboard_key_login`;
a session JWT always passes), and it is the single switch between this lane and
the retirement it was ordered to perform.

### 4.1 ⛔ CORRECTED 2026-12-05 — graph creation was never behind this flag

Door 5 originally listed `POST /v1/organizations/{id}/graphs` with the four management verbs. It does
not belong there, and this bundle recorded **one** payload for five verbs, so the row claimed more than
was measured. At this head:

- `create_org_graph` takes `get_current_org_gated`, not `get_current_org_session`
  (`tortoise/hosted_api.py:33459-33460`).
- `get_current_org_gated` never calls `_check_dashboard_key_login` (`:11684-11700`); the gate has one
  call site in the tree, inside `get_current_org_session` (`:11893`).
- `supabase_control.set_dashboard_key_login`'s docstring states the split outright: *“key-auth
  management calls return 403 dashboard_login_disabled; **graph endpoints keep accepting the key**”*
  (`tortoise/supabase_control.py:2079-2083`).
- A **measured** record already contradicted the row: `hosted_api.py:33315-33324` reports the
  2026-11-13 provisioning probe, on a real credential, finding this route *“the ONE working door”*.

What this does **not** establish is that provisioning works for the credential named in §2 — whether
it clears that door's deleg/scope arms was not measured here. It establishes only that the 403 in §4
cannot have come from this door.

## 5. `tortoise mcp-status` is not wrong — it grades a different key

```text
Tortoise MCP: DOWN [auth-rejected] (…/.mcp.json, stdio): Unauthorized: invalid API key …
```

with the **store's** key (`tt_32289f7…`, org `a28284790cff`) that is genuinely
dead, while the **same URL** answers `200` to `initialize`, `tools/list` and
`tools/call` with `~/keys.env`'s `tt_e7dbea6…`. The instrument is honest; the
lesson is that **`mcp-status` is not an operator-credential probe**, and a lane
that reads its `DOWN` as "no credential exists" will report a blocker that is not
there (which is what `#15245` did).

## 6. What is NOT changed by this evidence

- Nothing was frozen, dumped, declared, re-homed, tombstoned or purged. No
  control-plane write of any kind ran.
- The four `[PROBE #15138 …]` record rows are additive and are named here.
- `graph_event` is still **0 rows** for this org while `point` holds 214,817+
  (`#15170`/`#15176` corrected the earlier 0-row reading as RLS, not emptiness;
  the journal table itself is still empty). **Reported, not fixed** — it is a
  separate defect family (`#14746`/`#14273`), and it is what a replay of the
  journal would be missing if anyone tried to rebuild from events rather than
  from the record rows.

## Re-running

```bash
set -a; source ~/keys.env; set +a
K="$TORTOISE_MCP_API_KEY"

# 1 — the tenant's namespaces
curl -s -X POST https://api.premiselabs.co/mcp/ \
  -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":
       {"name":"tortoise_graph_overview","arguments":{"section":"graphs"}}}'

# 2 — the cap (expect 402 while the tenant is over it)
curl -s -X POST https://api.premiselabs.co/v1/points \
  -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
  -d '{"content":"[PROBE] allowance probe","kind":"observation"}'

# 3 — the ingestion door (expect -32006 while the tenant is over it)
#     … name=tortoise_mine_knowledge_from_session, arguments: {"items": [...]}

# 4 — the management set (expect 403 dashboard_login_disabled)
curl -s -X PATCH \
  "https://api.premiselabs.co/v1/graphs/g_0000000000000000probe?org_id=3326a01ea34ae595d84de5d8f9" \
  -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
  -d '{"name":"noop"}'
```

The lifecycle probe uses a **nonexistent** id on purpose: the auth gate answers
before any graph is resolved, so the 403 is the measurement and no graph can be
touched. Do not substitute a real id.
