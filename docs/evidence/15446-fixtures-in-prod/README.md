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
The pytest path was already isolated; the *probe* path was not. **19 of the 20 sessions** were
retired (the 20th is the row §4 records, whose census datum was bad rather than whose row is
impossible), together with **34 of the 35** graph Points, 8 operators and 6 of the 8 synthetic
entity stubs; the last
2 stubs were KEPT at retirement time and no committed artifact records their later removal — see §4
for what the artifact does and does not support.

## 1. The writer, with its call chain

Measured from the record (`GET /v1/sessions/{id}`), not inferred from the graph:

| field | value | what it proves |
|---|---|---|
| `harness` | `pi` | the writer copied a real producer's shape |
| `machine_id` | **`det-box`** (run 1), **`ctrl-box`** (run 2) | client-claimed (#2599) — a real producer sends `sha256(hostname\0username)`; these are experiment labels |
| `capture_lane` | `hook` | client-claimed — no hook produced these |
| `model` | `null` | a real pi capture carries the model that ran |
| turns | exactly 2 per session, and the recorded text is the contradiction: the `det-` arm says `"<Token> deploys to staging."` (`…-a`) vs `"<Token> deploys to production."` (`…-b`), and each `ctrl-` pair carries a numeric contradiction about a real product (Datadog retention 15 vs 30 days, Stripe retry 3 vs 7 days, PostgreSQL 20 vs 100, Sentry 10 vs 50) — `population-before.json` → `turns_detail`; the Kubernetes pair is **categorical** (`Always` vs `Never`) and its `-a` side appears only in `population-after.json`, because that row was unreadable in the before-census | a hand-built conversation, not a captured one, and every pair is designed to contradict itself |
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

⛔ **Where each leg is applied, exactly.** The **record** leg applies both legs per row. The
**graph** leg enumerates `session:<id>` Sources and can only apply the **id prefix** — a `:Source`
row carries no `machine_id` — so a fixture session whose id carried no fixture prefix would be
counted by the record leg and **not** by the graph census. Both fixture runs used `det-`/`ctrl-`
ids, so the two populations agreed here; the asymmetry is named rather than left for a reader to
assume the graph count is leg-complete.

## 2. Why the suite was not the writer (so nobody "fixes" conftest)

`tests/conftest.py::_process_global_isolation` already does the removal the incident suggests:

```python
for var in AMBIENT_ENV_GLOBALS:          # ("TORTOISE_API_URL", "TORTOISE_API_KEY")
    monkeypatch.delenv(var, raising=False)
```

It runs before every test (`tests/_verdict.py::AMBIENT_ENV_GLOBALS` = `("TORTOISE_API_URL", "TORTOISE_API_KEY")`).
⚠️ **That is narrower than "inside pytest a client cannot resolve either the hosted key or the
hosted URL", which is what this paragraph said.** The shipped bridge reads
`TORTOISE_API_KEY` **and** `TORTOISE_MCP_API_KEY` (`tortoise/mcp_client.py` → `_ENV_KEY_NAMES`, the
fleet alias first), and neither `TORTOISE_MCP_API_KEY` nor `TORTOISE_MCP_URL` is on the deletion
list. So inside pytest the *key* is still resolvable through the standard name — it is the same
secret this file says remains exported box-wide — and the URL falls back to the non-production
default only because nothing sets it. The leak was anything running **outside** pytest, which
inherits the shell; the suite's isolation is real but it does not cover the MCP names.

`_assert_test_graph` (`tortoise/projection/__init__.py`) is the other guard the issue asks about,
and it does **not** apply here: it is a **name check on destructive bulk wipes** (`test_` /
`tortoise_test` prefix), so it protects a projection REBUILD from wiping a named non-test graph.
The write path never asks it anything, and it cannot: a capture has no "is this production?"
question to answer — the graph name is the tenant's and the write is additive. The same idea
extended to the write path would have to decide *"is this capture a fixture?"* from content, which
is exactly the allowlist-shaped machinery the owner's ruling refuses.

## 3. The path, and what was NOT removed

**Measured, before the change:** the box's shell file exports the production team key under two
names. `TORTOISE_API_KEY` is the legacy alias:

```bash
# ~/keys.env:42 — STILL PRESENT on this box (measured 2026-12-06, file mtime 2026-11-12)
export TORTOISE_MCP_API_KEY="tt_…"
export TORTOISE_API_KEY="$TORTOISE_MCP_API_KEY"     # <- NOT removed
```

Every process a lane starts inherits both, so a one-line probe resolved a **write-capable client
to `live-v4`** with no declaration that anything was being written.

⛔ **CORRECTION — an earlier version of this section claimed the alias was removed.** It is not.
Measured on the box that produced the census: `~/keys.env:42` still carries the export, the file's
mtime is `2026-11-12 21:04` (untouched on 2026-12-06), the "reason recorded in place" is not there
(line 39-41 is the pre-existing `#10605` comment, which *argues for* the alias), and this lane's own
environment carries `TORTOISE_API_KEY` alongside `TORTOISE_MCP_API_KEY`. The `AFTER … key from
ambient env: ABSENT` transcript below was therefore **not reproducible on this box and is
withdrawn**. The incident precondition is **still open**.

It is not fixed here because it is not this repo's file: removing the export means editing the
box's own key file, which changes credential resolution for every lane on that box (agent-infra's
`scripts/orchestrator-harness/lane.sh` inherits the environment the controller sourced it into).
That is a box-provisioning change with fleet-wide blast radius, not a docs edit — recorded here so
the next actor closes it deliberately rather than reading a "Removed" that was never true.

What still works, measured, **with the alias still in place**:

| consumer | resolves | verified |
|---|---|---|
| hosted MCP — `.mcp.json` `tortoise` entry is a **stdio bridge** (`python3 -m tortoise.mcp_bridge`, `TORTOISE_MCP_URL`), which carries **no credential** and resolves the key per request | `TORTOISE_API_KEY` **first**, then `TORTOISE_MCP_API_KEY` (first set-and-non-blank wins) | `initialize` → **HTTP 200** |
| `scripts/tortoise-graph.sh` (fleet graph client) | `TORTOISE_MCP_API_KEY` **first** | reads the standard name |
| `tortoise …` CLI + `tortoise session capture` (the session-end hook) | ladder: env → cwd → `~/.tortoise/credentials.json` | ⛔ **env leg only** — neither store exists on this box (`~/.tortoise/credentials.json` and `./.tortoise` both absent, measured) |
| `tortoise-memory.mjs` (research skill, Steps 1.7/5.4) | **documented per-invocation**: `TORTOISE_API_KEY="$(zsh -ic 'printf %s "$TORTOISE_MCP_API_KEY"')" node …` | its own docs hand the key explicitly |

**Demonstration, before — with nothing removed** (`{}` body: the endpoint refuses at the validation
boundary, so nothing is written either way):

```text
BEFORE  key from ambient env: present
        POST /v1/sessions  -> HTTP 422 {"detail":[{"type":"missing","loc":["body","conversation"]…}]}
                              ^ authenticated: the write endpoint accepted the credential
```

**Residual, stated rather than papered over.** On this box the secret is reachable **one** way —
the environment, under two names (`TORTOISE_API_KEY` legacy alias at `~/keys.env:42`, and
`TORTOISE_MCP_API_KEY`), the first of which is required by the hosted MCP surface the fleet
mandates. `~/.tortoise/credentials.json` and `./.tortoise` are **both absent** here (measured), so
the CLI/capture store is a *documented second leg of the credential ladder*, not a live path on
this machine — the row above says so, and this paragraph must not contradict it. A process that
*deliberately* reads the env can still write to the live graph. Removing that would break the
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
| fixture Points attached to those Sources | **35** | **0** (graph cell — see the Points row below) |
| fixture session rows in the record | **20** (see below) | **1 present / 19 absent (404)** |
| turns | 38 of the 19 rows the before-census could read (the 20th's 2 turns make **40**) | **2** |
| extracted points (record detail) | 37 | **34 ids re-read: 0 resolve** |
| operators adjacent to fixture Points | **8** | **8 named; re-read: 0 resolve** |
| synthetic / fixture-invented entity stubs | **8** | **6 report `deleted` + 2 kept; re-read: 0 resolve** |
| `GET /v1/sessions` rows still matching a fixture leg | 0 (outside the 50-row window) | 0 |

⛔ **The re-read's own shortfall — and it IS in the committed JSON.** The
re-read population is derived from `per_id[*].points`, so it sees **34 distinct** ids: `37` is 37
*entries* over those 34 (three ids sit under two sessions), while `graph.fixture_points` is **35** —
the extra one is the graph-attached Point of the record-absent row, whose record row has no
`points` key and which therefore appears in no re-read. The probe now records that distinction
(`duplicate_entries` / `unread_by_this_recheck`, the latter measured against the GRAPH's count), and
the committed `population-after.json` carries those counts: `source_graph_fixture_points: 35`,
`duplicate_entries: 3`, `unread_by_this_recheck: 1`. ⛔ That last value was **3** for a while — the
superseded `fixture_extracted_points - named` arithmetic, which counts duplication as silence — so
the derived counts were recomputed from the same committed inputs the probe reads, leaving the raw
readings (`named`, `resolving`, `rows`, `control`) untouched. It is read here as 34 of the 35 graph
Points; the missing one is the same row §4 records below, and it is **not** claimed retired.

The operator and stub `before` counts are the **report's** population, gathered from the 19
readable record rows (the `record_absent` row contributes no Points to walk, so no neighbourhood),
and a ninth removal — the Zenworth mitigation — happened outside the report and is not in them.

⛔ **Every `after` cell above is a READING, and the first version of this table was not.** The
before-population is enumerated from the graph, and retirement is what empties that graph — so an
after-census that derives its ids from the graph again probes **zero** ids and reports `0` by
arithmetic. That is what the first commit did (`record 0/0`, `turns 0`), and it contradicted the
finding recorded further down this section, which reports the surviving row and its two turns. The
after-census now takes its population from `--ids-from population-before.json`, so it asks the
record about all 20 ids whether or not their Sources still exist. Two more columns had the same
defect and are named here rather than quietly fixed:

* **Points.** `graph.fixture_points` still sums over the structure retirement empties, so its `0`
  is arithmetic. The **34 distinct Point ids** the before-census committed are re-read one by one
  (`points_recheck` in `population-after.json`): **0 resolve**. (Its `points` lists hold **37
  entries over 34 distinct ids** — three ids appear under two sessions — so the gap from the
  server's `extracted: 37` counter is duplication, not three Points the census could not name.)
* **Operators and stubs.** `--verify-retirement retirement.json` re-reads every id the report
  names: **8 operators, 6 deleted stubs and 2 kept stubs named — 0 of 16 resolve.** ⛔ Those 8 and 8
  are the report's population, gathered from the **19 readable** rows: a row the census could not
  read contributes nothing to the gather, so this is the readable subset, not a proof that no
  fixture neighbourhood existed elsewhere. A ninth removal (the Zenworth mitigation) is documented
  below as having happened outside the report; it is **not** in these counts.

**Both controls are drawn from OUTSIDE the fixture population** — a `session:` Source the census did
not classify as a fixture, and a Point attached to it — so a fully-retired population does not
starve them. (An earlier version took the control from a surviving fixture row, which made a
*clean* result report `verifiable: false` while an incomplete one passed.) A control is **required**
wherever a leg claims to verify: if none resolves, the run exits 2 as **unverifiable** — an absent
control is a failed gate, never a pass.

Re-measured read-only (no `--apply`); the timestamp and every count are in
`population-after.json:measured_at_utc`:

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
(while the edges still existed) and removed through `tortoise_delete_knowledge`; all 8 were
recorded `deleted: true` at delete time and none of the 8 ids resolves on a re-read. One further
mitigation (`1a24bfb78dc-…`, "[MITIGATION] … Zenworth production deployment") was removed through
the same door **after** the points were gone, and is therefore **not in `retirement.json`'s operator
list** — this file records it as a removal that happened outside the committed report, not as one
the report supports. Entity stubs were deleted only when nothing remained attached: **6 carry `deleted: true`
and the two `Stripe*` stubs were KEPT with `attached: 1`** — that is what `retirement.json` records,
but ⛔ **it is not a server confirmation**: the file was produced by the driver this PR supersedes,
whose stub rows wrote `deleted: true` as a **literal** after issuing the calls (the fixed driver
reads the server's own `deleted`/`found` instead). So for those 6 the report is a claim, not
proof — the only counter-evidence is the re-read, which per the caveat below has no `:Object`
control. **No committed artifact records a later removal of the two `Stripe*` stubs**, so the table
says `2 kept`, not `2 deleted`. (An earlier version of this paragraph asserted a second pass; the
artifact does not support it, and the mitigation above is treated as unrecorded for exactly the
same reason.)

⛔ **The operator loop now refuses to delete an operator whose ends are not all fixture Points.**
The gather walks one hop from each fixture Point, so it reaches every operator adjacent to a fixture
Point — including one that entity resolution minted against a **real** Point. The `ctrl-` arm is
deliberately full of real product names (Kubernetes / Stripe / Sentry / Datadog / PostgreSQL),
which is exactly the corpus where a resolution could attach a real Point to an operator this driver
would then delete. That is the same hazard the stub loop has always guarded ("delete only when
nothing remained attached"); the operator loop had no equivalent guard, and a non-fixture neighbour
now **keeps** the operator and is named in the report under `operators_kept`. The 8 operators above
were retired before this guard existed — each is named in `retirement.json` by id with the server's
own `deleted` receipt, and none of the 8 ids resolves on a re-read. (The committed report's operator
rows carry `{id, deleted, result}`; `touched` — the fixture Points each was gathered from — is
emitted by the DRY RUN's plan rows and by `operators_kept`, so this file does not claim the report
names it. ⛔ The dry run writes NOTHING: it emits no session `DELETE`, no operator delete and no
stub delete — a merge once dropped that gate for operators. ⛔ **That gate is NOT covered by a
committed test.** This PR adds only these six evidence files, and nothing under `tests/` references
either probe, so a future merge can drop the gate again and CI will stay green. What protects it is
the guard ordering the code states (each mutating call site sits behind its own `if not
args.apply`, with the operator and stub guards evaluated *before* the gate so the plan stays
complete) and this lane's hand-run verifying zero delete attempts in dry-run mode — not a red
check.)

⛔ **The scope of that re-read, exactly.** The controls are a live `:Session` and a live `:Point`
(both resolved), so the door is proven to answer for those two kinds. It has **no live `:Object`
control**, so "does not resolve" for the 8 stubs is consistent with removal and is the reading the
door gives, but it is not proof that the same door would resolve an Object that still exists. The
stub row above says `re-read: 0 resolve`, not `0 exist`, for that reason.

### ⛔ The one row that was never retired — `ctrl-Kubernetes-a-1796573569`

**The cause is a bad census datum, not an unretirable row.** The first version of this section
reported that `DELETE` answered 404, that the MCP delete door could not resolve the node, and that
the caches did not hold it. None of those is reproducible from the committed artifacts, and the
last one is contradicted by this file's own control.

What the artifacts show:

* `retirement.json:record_absent` lists this id. That list is written by the driver's
  `record != present` branch — the branch that retires **Points by id** and never issues the
  session `DELETE`. So the container was **never attempted** for this row.
* The census datum that put it there was `{"record": "absent"}` with **no `http_status`** — the
  pre-fix `_get` collapsed every non-404 error into `absent`. A collapse is not a 404, so
  "the row is gone" was never a reading.
* A fresh read disagrees with it: the same id answers **`200`, 2 turns** (`population-after.json`).
* The same file walks that id through `explore_connections` explicitly
  (`residual_cache_reads`): **`cache_resolves: true`** — a `:Session` node with this id is still in
  the graph. "The cache does not hold them" does not hold; the §4 table's graph cell counts
  `session:<id>` **Sources**, which is why a surviving node is invisible to it. That walk is a
  *measurement of this row*, not an inference from the run's control: the controls are drawn from
  outside the fixture population, so this id is deliberately **not** one — an earlier draft of this
  paragraph cited it as the control and was wrong.

So the state is: the **row remains** — record `200` with 2 turns, and a node with that id resolves
in the cache (`residual_cache_reads: cache_resolves: true`, every connection bucket 0). **Its two
turn Points are not measured by any committed artifact** — no artifact reads a turn-Point id, so
"the turn Points remain" is not a reading and is not claimed here (`explore_connections` reporting
0 attached Points is consistent with them having been retired, but that is an absence from a
connection list, not a read of the ids). **What happened to its `pt_e8ecc85a…` Point and its
`:Source` stub is also not in any committed artifact:** the before-census row for this id carries no
`points` key (it was written by the collapsed-`absent` path), so the Points-by-id branch iterated an
empty list, and `retirement.json` contains no `deleted_point` for it. An earlier draft asserted those two "were retired successfully"; the
artifact does not support that, so it is retracted rather than repeated — the same class as the two other unrecorded
removals below. Nothing was forced in this lane either: retiring it means a destructive `DELETE`
against the production tenant, and this evidence lane does not perform production writes to a row
whose classification it cannot re-derive independently. The cause is recorded here so the next lane
can retire it deliberately instead of concluding it is impossible: the driver now (a) records
`unreadable` separately from `absent`, and (b) fails closed, so a row can no longer be skipped
because its census read failed.

⛔ **The census `before` cell for this row is therefore an artifact of the defect this PR fixes.**
The pre-delete population was 20 rows in the record, not 19; the `1 absent` in the table above is
the collapsed error, and a re-read today returns the row.

## 5. Metering — yes, it billed

Every one of the 20 captures came back `extraction: {"status": "stored-and-processed",
"extractor": "v2", "outcome_known": true}` — i.e. the extraction LLM pass **ran** on all of them
(not merely stored), so the extraction model calls were charged for fixture text. Units: **20
captures / 40 turns / 37 extraction events / 8 operators**. The `38` the before-census reports is
a sum over the 19 rows it could READ — `ctrl-Kubernetes-a-…` came back as a collapsed `absent` with
no `turns` field, and the after-census reads the same id with `turns: 2`. At the writer's stated 2
turns per capture, 20 captures are 40 turns: **the charge follows the population, not the readable
subset.**

⛔ **Two claims the committed artifacts do not carry, stated so they are not read as measured:**

* **Embeddings.** This file cannot show that each extracted Point was embedded — the census records
  `extraction.{status, extractor, outcome_known}` and nothing else. Whether the embed meter was hit
  is therefore **not established here**.
* **The quota figure.** An earlier draft quoted `points.used` 2,293 of 100,000,000 "at the
  after-read"; that number appears in **none** of the committed JSON files and the census records
  no quota field, so it is withdrawn. What is supported is that the captures were billed for
  extraction (above) and that the tenant key exposes no usage endpoint (`/v1/usage` is not on the
  surface; only `/v1/billing/*`), so a token/dollar figure is not readable from this box.

## 6. What this evidence does not claim

* It does not claim the writer was a specific lane or person: the record carries no key id on a
  session, only `actor_user_id` (the account's user, shared by every legitimate capture on this
  tenant). The corpus, the `machine_id` labels and the timestamps place it at the `#15428`
  investigation; the exact authoring process is **not** in the record.
* It does not claim the suite can reach production — it cannot, and that is measured above.
* It does not claim the removal closes every path. It closes the **inherited** one; the two
  producer-owned credentials remain by design (see §3's residual).
