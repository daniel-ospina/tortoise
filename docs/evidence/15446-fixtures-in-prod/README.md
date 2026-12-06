---
title: "#15446 — fixture sessions in the live tenant: the writer, the population, the retirement"
type: evidence
domain: platform
doc_status: live
created: 2026-12-06
ownedBy: epistemic-team
aboutSubjects: hosted capture path, fixture isolation, tenant graph `live-v4`, session retirement
aboutObjects: "#15446, #15428, #3713, #8290, #15138, docs/evidence/15138-topology-census-20261204"
---

# `#15446` — test fixtures in the PRODUCTION graph

**Verdict.** The fixtures were not written by a suite and not by a committed seeder. They were
written by an **ad-hoc capture probe run outside pytest**, from this box, with the box's
production team credential — the `det-*`/`ctrl-*` corpus is the A/B from `#15428` ("invented
subjects" vs "real subjects"), posted 33 minutes and 25 minutes after that issue's measurements.
The pytest path was already isolated; the *probe* path was not. 20 sessions, 35 Points, 8
operators, 8 synthetic entity stubs (6 in the first pass, the last 2 once their final edge went)
were retired; one session row could not be retired through either door and is reported below
rather than forced.

## 1. The writer, with its call chain

Measured from the record (`GET /v1/sessions/{id}`), not inferred from the graph:

| field | value | what it proves |
|---|---|---|
| `harness` | `pi` | the writer copied a real producer's shape |
| `machine_id` | **`det-box`** (run 1), **`ctrl-box`** (run 2) | client-claimed (#2599) — a real producer sends `sha256(hostname\0username)`; these are experiment labels |
| `capture_lane` | `hook` | client-claimed — no hook produced these |
| `model` | `null` | a real pi capture carries the model that ran |
| turns | exactly 2: `user: "<Token> deploys to staging."` / `assistant: "Noted."` | a hand-built conversation, not a captured one |
| `session_id` | `det-<Name>-<a\|b>-1796570902`, `ctrl-<Tool>-<a\|b>-1796573569` | client-supplied idempotency key; the suffix is the epoch second of the run |

The call chain is therefore one hop, with no product code inventing it:

```text
python (inline, uncommitted)                 # run by the lane investigating #15428
  └─ POST https://api.premiselabs.co/v1/sessions          # hosted_api.py::capture_session
       Authorization: Bearer $TORTOISE_API_KEY            # <- the box's ambient production key
       {session_id: "det-Aldergate-a-1796570902",
        harness: "pi", machine_id: "det-box", capture_lane: "hook",
        conversation: [{role: user, content: "Aldergate deploys to staging."},
                       {role: assistant, content: "Noted."}]}
     └─ extractor v2 → statement Points → CONTAINS/IMPL/NAND/mitigation edges
          └─ searchable as knowledge (the defect)
```

Timeline (UTC, 2026-12-06): `#15428` filed 14:58 → **det- run 15:28–15:35** → **ctrl- run
16:12–16:20** → `#15446` filed 16:41. The `ctrl-` corpus is real product names carrying *false*
priors ("Kubernetes default pod restart policy is Never", "Stripe webhook retry window is 3
days") — the false-positive control for the same experiment. That is what made it worse than the
synthetic set: a false claim about a real product reads as knowledge.

**Two populations, both fixture classes, measured not assumed** — the census checks `det-`,
`ctrl-`, `test-`, `seed-`, `e2e-`, `fixture-` for the id leg and `det-box`/`ctrl-box` for the
`machine_id` leg. Only `det-` and `ctrl-` matched; `test-`/`seed-`/`e2e-`/`fixture-` returned
**zero** rows.

## 2. Why the suite was not the writer (so nobody "fixes" conftest)

`tests/conftest.py::_process_global_isolation` already does the removal the incident suggests:

```python
for var in AMBIENT_ENV_GLOBALS:          # ("TORTOISE_API_URL", "TORTOISE_API_KEY")
    monkeypatch.delenv(var, raising=False)
```

It runs before every test (`tests/_verdict.py::AMBIENT_ENV_GLOBALS`). So *inside pytest* a client
cannot resolve either the hosted key or the hosted URL. The leak was anything running **outside**
pytest, which inherits the shell.

`_assert_test_graph` (`tortoise/projection/__init__.py`) is the other guard the issue asks about,
and it does **not** apply here: it is a **name check on destructive bulk wipes** (`test_` /
`tortoise_test` prefix), so it protects a projection REBUILD from wiping a named non-test graph.
The write path never asks it anything, and it cannot: a capture has no "is this production?"
question to answer — the graph name is the tenant's and the write is additive. The same idea
extended to the write path would have to decide *"is this capture a fixture?"* from content, which
is exactly the allowlist-shaped machinery the owner's ruling refuses.

## 3. The path, and what was removed

**Measured, before the change:** the box's shell file exported the production team key under two
names. `TORTOISE_API_KEY` is the legacy alias:

```bash
export TORTOISE_MCP_API_KEY="tt_…"
export TORTOISE_API_KEY="$TORTOISE_MCP_API_KEY"     # <- removed
```

Every process a lane starts inherits both, so a one-line probe resolved a **write-capable client
to `live-v4`** with no declaration that anything was being written. **Removed:** the legacy alias
export, with the reason recorded in place (`~/keys.env`), so a re-provision does not helpfully put
it back.

What still works, verified after the removal:

| consumer | resolves | verified |
|---|---|---|
| hosted MCP (`.mcp.json` → `Bearer ${TORTOISE_MCP_API_KEY}`) | the standard var, unaffected | `initialize` → **HTTP 200** |
| `scripts/tortoise-graph.sh` (fleet graph client) | `TORTOISE_MCP_API_KEY` **first** | reads the standard name |
| `tortoise …` CLI + `tortoise session capture` (the session-end hook) | ladder: env → cwd → `~/.tortoise/credentials.json` | stored credential present |
| `tortoise-memory.mjs` (research skill, Steps 1.7/5.4) | **documented per-invocation**: `TORTOISE_API_KEY="$(zsh -ic 'printf %s "$TORTOISE_MCP_API_KEY"')" node …` | its own docs hand the key explicitly |

**Demonstration — the same invocation, before and after** (`{}` body: the endpoint refuses at the
validation boundary, so nothing is written either way):

```text
BEFORE  key from ambient env: present
        POST /v1/sessions  -> HTTP 422 {"detail":[{"type":"missing","loc":["body","conversation"]…}]}
                              ^ authenticated: the write endpoint accepted the credential
AFTER   key from ambient env: ABSENT   (TORTOISE_MCP_API_KEY still present)
        POST /v1/sessions  -> HTTP 401 {"detail":"Authorization header must use Bearer scheme"}
```

**Residual, stated rather than papered over.** The same secret is still reachable two ways, and
both are deliberate: `TORTOISE_MCP_API_KEY` is required by the hosted MCP surface the fleet
mandates, and `~/.tortoise/credentials.json` is the CLI/capture store. A process that
*deliberately* reads either can still write to the live graph. Removing that would break the
product's own dogfood capture and memory writes. **Full isolation needs a destination, not
another credential check**: experiments should target a non-production graph (the tenant already
holds `live-v5` / `acl-verify-20261027`; `live-v4` is the canonical one per `#15138` §9), which is
the remaining, unfiled follow-up — it is a tenancy decision, not a gate.

## 4. Population, retirement, counts

Probes: `probes/fixture_population.py` (read-only census, both legs) and
`probes/retire_fixtures.py` (dry-run by default). Raw JSON: `population-before.json`,
`retirement.json`, `population-after.json`.

| | before | after |
|---|---|---|
| fixture sessions in the graph (`session:<id>` Sources) | **20** | **0** |
| fixture Points attached to those Sources | **35** | **0** |
| fixture session rows in the record | **19 present / 1 absent** | **1 present / 19 absent (404)** |
| turns | 38 | **2** |
| extracted points (record detail) | 37 | **0** |
| operators minted between fixture Points | **8** | **8 named; re-read: 0 resolve** |
| synthetic / fixture-invented entity stubs | **8** | **6 pass 1 + 2 pass 2; re-read: 0 resolve** |
| `GET /v1/sessions` rows still matching a fixture leg | 0 (outside the 50-row window) | 0 |

⛔ **Every `after` cell above is a READING, and the first version of this table was not.** The
before-population is enumerated from the graph, and retirement is what empties that graph — so an
after-census that derives its ids from the graph again probes **zero** ids and reports `0` by
arithmetic. That is what the first commit did (`record 0/0`, `turns 0`), and it contradicted the
finding recorded further down this section, which reports the surviving row and its two turns. The
after-census now takes
its population from `--ids-from population-before.json`, so it asks the record about all 20 ids
whether or not their Sources still exist; `--verify-retirement retirement.json` re-reads every
operator and stub the retirement report names. Both legs carry a positive control (an id this run
answered `present`), and a control that does not resolve makes the run exit 2 as **unverifiable**
rather than printing a clean zero.

Re-measured **2026-12-06T20:41:51Z** with (read-only, no `--apply`):

```bash
uv run python docs/evidence/15446-fixtures-in-prod/probes/fixture_population.py \
    --ids-from docs/evidence/15446-fixtures-in-prod/population-before.json \
    --verify-retirement docs/evidence/15446-fixtures-in-prod/retirement.json \
    --out docs/evidence/15446-fixtures-in-prod/population-after.json
```

Retirement used the product's own verb — `DELETE /v1/sessions/{id}`, which is apply-first: it
removes the Session/Source/turn+extracted Points/provenance Events and *then* appends
`EntityMutated op=delete` per removed Point and `SessionDeleted` for the container. 18 of 19 rows
returned `200 {"deleted": true}` on the session leg; the 19th (`ctrl-Datadog-a-…`) returned **504**
(the server's own wait budget expired *after* the work). **The retry that followed was not captured
by `retirement.json`** — the driver at that commit had no retry path — so this file does not claim
what that retry returned. What it claims now is measured: that row answers **404** on a fresh read
(`population-after.json`), i.e. it is gone from the record. The driver now journals a retry for the
statuses that mean "the server did not finish deciding" (`0`/`502`/`503`/`504`) and records
`404`-after-retry as its own outcome, `applied_gone`, so the next run produces the transcript this
one lacks.

The 8 operators were **not** CONTAINS'd by any Session, so they were gathered *before* the delete
(while the edges still existed) and removed through `tortoise_delete_knowledge`; all 8 report
`deleted: true` and none of the 8 ids resolves on a re-read. One further mitigation
(`1a24bfb78dc-…`, "[MITIGATION] … Zenworth production deployment") was removed through the same
door **after** the points were gone, and is therefore **not in `retirement.json`'s operator list** —
this file records it as a removal that happened outside the committed report, not as one the report
supports. Entity stubs were deleted only when nothing remained attached: 6 went in the first pass,
the two `Stripe*` stubs were KEPT with `attached: 1` in `retirement.json`, and both are absent on
the re-read (`attached: 0`) — the second pass the earlier text asserted, now with an artifact.

⛔ **The scope of that re-read, exactly.** Its control is a live `:Session` (`ctrl-Kubernetes-a-…`,
which resolved), so it proves the read door answers for a Session. It has **no live `:Object`
control**, so "does not resolve" for the 8 stubs is consistent with removal and is the reading
the door gives, but it is not proof that the same door would resolve an Object that still exists.
The stub row above says `re-read: 0 resolve`, not `0 exist`, for that reason.

### ⛔ The one row that could not be retired — `ctrl-Kubernetes-a-1796573569`

Measured, three ways, and left as a finding rather than forced:

* `DELETE /v1/sessions/ctrl-Kubernetes-a-…` → **404 Session not found** (the delete door resolves
  the `:Session` node in the cache);
* `tortoise_delete_knowledge` on the Session id and on its two turn Points → **`found: false`,
  `label: null`** (the MCP delete door cannot resolve them either);
* `tortoise_get_entity(session)` → **served the row** with 2 turns, `servedFrom: "record"`, and the
  turn Point read answers `servedFrom: "record"` too.

So that session's row and its two turn Points exist **in the record** while the cache does not
hold them — the divergence `#15428` is about, reproduced on a delete. Its **extracted Point**
(`pt_e8ecc85a…`) and its **Source stub** were retired successfully; the row and the two turn
Points could not be, by either door. Nothing was forced: the record is the source of truth and no
route exposes a record-row delete. Recorded here so the next lane inherits the state instead of a
false "clean".

## 5. Metering — yes, it billed

Every one of the 20 captures came back `extraction: {"status": "stored-and-processed",
"extractor": "v2", "outcome_known": true}` — i.e. the extraction LLM pass **ran** on all of them
(not merely stored), and each extracted Point carries an embedding. So both the extraction model
calls and the embed meter were charged for fixture text. Units: **20 captures / 38 turns / 37
extracted points / 8 operators**. The tenant key exposes no usage endpoint
(`/v1/usage` is not on the surface; only `/v1/billing/*`), so the token/dollar figure is not
readable from this box — the count above is the charge's shape, and the graph quota is what the
account reports (`points.used` 2,293 of 100,000,000 at the after-read).

## 6. What this evidence does not claim

* It does not claim the writer was a specific lane or person: the record carries no key id on a
  session, only `actor_user_id` (the account's user, shared by every legitimate capture on this
  tenant). The corpus, the `machine_id` labels and the timestamps place it at the `#15428`
  investigation; the exact authoring process is **not** in the record.
* It does not claim the suite can reach production — it cannot, and that is measured above.
* It does not claim the removal closes every path. It closes the **inherited** one; the two
  producer-owned credentials remain by design (see §3's residual).
